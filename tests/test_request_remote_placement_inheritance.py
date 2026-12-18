"""Request-level remote placement pins inherit onto authored task rows.

The trap this covers: a request authored with ``backend_id`` + ``requested_model``
and no ``remote_target_id`` anywhere runs every task in the local executor
container, where the work is silently lost. ``create_request`` now carries a
``remote_target_id`` down to every agent entry in its ``task_plan``.

What dispatch reads is the task ROW, so every assertion here queries the row
rather than trusting the tool's return payload.
"""

import json

import pytest_asyncio
from mcp.server import MCPServer as FastMCP

from lucent.auth import set_current_user
from lucent.tools.requests import register_request_tools

MODEL_ID = "qwen3-coder"


@pytest_asyncio.fixture
async def mcp(db_pool):
    m = FastMCP("test")
    register_request_tools(m)
    return m


@pytest_asyncio.fixture
async def auth_user(test_user):
    set_current_user(
        {
            "id": test_user["id"],
            "organization_id": test_user["organization_id"],
            "role": "member",
            "display_name": "Test User",
            "email": "test@test.com",
        }
    )
    yield test_user
    set_current_user(None)


@pytest_asyncio.fixture(autouse=True)
async def cleanup_placement_rows(db_pool, test_organization):
    """Leave the org empty so the shared user-teardown FK checks still pass."""
    yield
    org_id = str(test_organization["id"])
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM requests WHERE organization_id = $1::uuid", org_id
        )
        await conn.execute(
            "DELETE FROM tasks WHERE organization_id = $1::uuid", org_id
        )
        await conn.execute(
            "DELETE FROM remote_instances WHERE organization_id = $1::uuid", org_id
        )
        await conn.execute(
            "DELETE FROM backends WHERE organization_id = $1::uuid", org_id
        )
        await conn.execute(
            "DELETE FROM agent_definitions WHERE organization_id = $1::uuid", org_id
        )


@pytest_asyncio.fixture(autouse=True)
async def approved_code_agent(db_pool, test_user):
    """create_request refuses a plan with no approved agent definition."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO agent_definitions
                   (name, organization_id, content, status, owner_user_id)
               VALUES ('code', $1::uuid, 'test definition', 'active', $2::uuid)
               ON CONFLICT (name, organization_id) DO UPDATE
                   SET status = 'active', owner_user_id = EXCLUDED.owner_user_id""",
            str(test_user["organization_id"]),
            str(test_user["id"]),
        )


@pytest_asyncio.fixture
async def backend(db_pool, test_organization):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO backends (organization_id, name, engine, provider)
               VALUES ($1::uuid, 'placement-backend', 'langchain', 'openai')
               RETURNING id""",
            str(test_organization["id"]),
        )
    return str(row["id"])


@pytest_asyncio.fixture
async def engine_remote(db_pool, test_organization):
    """A remote advertising the engine executor, which the pin requires."""
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO remote_instances (organization_id, name, capabilities)
               VALUES ($1::uuid, 'placement-remote',
                       '{"executor": "engine", "executors": ["engine", "shell"]}'::jsonb)
               RETURNING id""",
            str(test_organization["id"]),
        )
    return str(row["id"])


async def _call(mcp, tool_name: str, args: dict | None = None) -> dict | list:
    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


async def _task_rows(db_pool, request_id: str) -> list[dict]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT remote_target_id, execution_config, backend_id, model,
                      task_kind
                 FROM tasks
                WHERE request_id = $1::uuid
                ORDER BY sequence_order""",
            request_id,
        )
    return [dict(row) for row in rows]


async def test_request_remote_pin_inherits_onto_task_row(
    mcp, auth_user, db_pool, backend, engine_remote
):
    """The pin reaches the row dispatch reads, with the engine executor."""
    result = await _call(
        mcp,
        "create_request",
        {
            "title": "Pinned placement",
            "description": "Run this on the laptop.",
            "backend_id": backend,
            "requested_model": MODEL_ID,
            "remote_target_id": engine_remote,
            "task_plan": [{"title": "Do the work"}],
        },
    )
    assert "error" not in result, result

    rows = await _task_rows(db_pool, str(result["id"]))
    assert len(rows) == 1
    row = rows[0]
    assert str(row["remote_target_id"]) == engine_remote
    assert row["execution_config"] == {"executor": "engine"}
    assert str(row["backend_id"]) == backend
    assert row["model"] == MODEL_ID
    assert row["task_kind"] == "agent"


async def test_local_request_acquires_no_remote_pin(
    mcp, auth_user, db_pool, backend
):
    """Positive control: an ordinary local request stays local."""
    result = await _call(
        mcp,
        "create_request",
        {
            "title": "Local placement",
            "backend_id": backend,
            "requested_model": MODEL_ID,
            "task_plan": [{"title": "Do the work"}],
        },
    )
    assert "error" not in result, result

    rows = await _task_rows(db_pool, str(result["id"]))
    assert len(rows) == 1
    assert rows[0]["remote_target_id"] is None
    assert rows[0]["execution_config"] is None
    assert str(rows[0]["backend_id"]) == backend
    assert rows[0]["model"] == MODEL_ID


async def test_request_remote_pin_without_task_plan_is_refused(
    mcp, auth_user, backend, engine_remote
):
    """A planner decomposition has nowhere to carry the pin, so refuse it."""
    result = await _call(
        mcp,
        "create_request",
        {
            "title": "Pin with no plan",
            "backend_id": backend,
            "requested_model": MODEL_ID,
            "remote_target_id": engine_remote,
        },
    )
    assert "error" in result
    assert "task_plan" in result["error"]
