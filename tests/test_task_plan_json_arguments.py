"""MCP argument-model coercion for JSON-encoded ``task_plan`` payloads.

The gap these tests pin: a task-plan entry whose ``execution_config`` arrived
as JSON text reached the tool body as a ``str`` and was rejected there with
``execution_config must be an object``. The argument model now decodes it.

A top-level ``task_plan`` string is already decoded before this model runs —
FastMCP's ``pre_parse_json`` handles a JSON string in a top-level field — so
the parity test below is a guard, not a regression that failed before this
change. The nested form is the one that genuinely failed, and the malformed
form must keep rejecting with the received text echoed.
"""

import json
from uuid import uuid4

import pytest
import pytest_asyncio
from mcp.server import MCPServer as FastMCP
from mcp.server.mcpserver.exceptions import ToolError

from lucent.auth import set_current_user
from lucent.tools.requests import register_request_tools

#: Task columns compared between a native plan and a JSON-encoded one.
_PLAN_FIELDS = (
    "title",
    "description",
    "agent_type",
    "sequence_order",
    "task_kind",
    "execution_config",
    "output_contract",
    "backend_id",
    "remote_target_id",
    "status",
)


@pytest_asyncio.fixture
async def mcp(db_pool):
    """A FastMCP instance with the request tools registered."""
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
async def cleanup_requests(db_pool, test_organization):
    yield
    org_id = test_organization["id"]
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM requests WHERE organization_id = $1", org_id)
        await conn.execute(
            "DELETE FROM agent_definitions WHERE organization_id = $1", org_id
        )


@pytest_asyncio.fixture
async def remote(db_pool, auth_user):
    """An active remote reporting the engine executor."""
    from lucent.db.remotes import RemoteRepository

    repo = RemoteRepository(db_pool)
    org_id = str(auth_user["organization_id"])
    row, _token = await repo.create(
        org_id=org_id,
        name=f"test-remote-{uuid4().hex[:8]}",
        created_by=str(auth_user["id"]),
        description="Unit-test remote",
    )
    await repo.record_reported_capabilities(
        str(row["id"]), org_id, {"executor": "engine"}
    )
    yield row
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM remote_instances WHERE organization_id = $1", org_id
        )
        await conn.execute(
            "DELETE FROM api_keys WHERE user_id IN (SELECT id FROM users "
            "WHERE organization_id = $1 AND external_id LIKE 'remote-agent:%')",
            org_id,
        )
        await conn.execute(
            "DELETE FROM users WHERE organization_id = $1 "
            "AND external_id LIKE 'remote-agent:%'",
            org_id,
        )


async def _call(mcp, tool_name: str, args: dict | None = None) -> dict | list:
    """Call an MCP tool and parse the JSON response."""
    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


async def _ensure_code_agent(db_pool, user) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO agent_definitions "
            "(name, organization_id, content, status, owner_user_id) "
            "VALUES ($1, $2, $3, 'active', $4) "
            "ON CONFLICT (name, organization_id) DO UPDATE SET "
            "status = 'active', owner_user_id = EXCLUDED.owner_user_id",
            "code",
            user["organization_id"],
            "test definition",
            user["id"],
        )


# ── JSON text must behave like the native structure ───────────────────────


@pytest.mark.asyncio
async def test_task_plan_json_text_yields_the_same_plan_as_a_native_list(
    mcp, auth_user, db_pool
):
    """Parity guard: a valid JSON string and the native list create one plan.

    FastMCP already pre-parses a top-level JSON string, so this held before the
    argument-model coercion too; it exists so that stays true.
    """
    from lucent.db.requests import RequestRepository

    await _ensure_code_agent(db_pool, auth_user)
    org_id = str(auth_user["organization_id"])
    repo = RequestRepository(db_pool)
    plan = [
        {
            "title": "Collect host facts",
            "description": "Report the host's uname and disk usage.",
            "agent_type": "code",
            "sequence_order": 0,
        }
    ]

    native = await _call(
        mcp, "create_request", {"title": f"native {uuid4().hex[:8]}", "task_plan": plan}
    )
    encoded = await _call(
        mcp,
        "create_request",
        {"title": f"encoded {uuid4().hex[:8]}", "task_plan": json.dumps(plan)},
    )

    assert "error" not in native, native
    assert "error" not in encoded, encoded
    native_tasks = (await repo.list_tasks(native["id"], org_id=org_id))["items"]
    encoded_tasks = (await repo.list_tasks(encoded["id"], org_id=org_id))["items"]
    assert len(native_tasks) == len(encoded_tasks) == 1
    assert {field: native_tasks[0].get(field) for field in _PLAN_FIELDS} == {
        field: encoded_tasks[0].get(field) for field in _PLAN_FIELDS
    }


@pytest.mark.asyncio
async def test_task_plan_entry_execution_config_json_text_is_decoded(mcp):
    """Failing-first: a nested ``execution_config`` string becomes an object.

    Before the coercion the model handed the string through unchanged, so the
    tool body saw ``str`` and rejected it with "execution_config must be an
    object".
    """
    tool = mcp._tool_manager.get_tool("create_request")
    plan = [
        {
            "title": "Remote session",
            "agent_type": "code",
            "execution_config": json.dumps({"executor": "engine"}),
        }
    ]

    validated = tool.fn_metadata.validate_arguments({"title": "t", "task_plan": plan})

    assert validated["task_plan"][0]["execution_config"] == {"executor": "engine"}


# ── Malformed text is rejected with the received payload echoed ───────────


@pytest.mark.asyncio
async def test_malformed_task_plan_json_text_is_rejected_with_the_text(mcp):
    malformed = "[{not json"

    with pytest.raises(ToolError) as excinfo:
        await _call(mcp, "create_request", {"title": "bad", "task_plan": malformed})

    message = str(excinfo.value)
    assert "create_requestArguments" in message
    assert "task_plan" in message
    assert malformed in message


# ── Positive control: the native structure still validates ───────────────


@pytest.mark.asyncio
async def test_native_task_plan_still_validates(mcp, auth_user, db_pool):
    await _ensure_code_agent(db_pool, auth_user)

    result = await _call(
        mcp,
        "create_request",
        {
            "title": f"native control {uuid4().hex[:8]}",
            "task_plan": [{"title": "Only step", "agent_type": "code"}],
        },
    )

    assert "error" not in result, result
    assert result["tasks_created"] == 1


# ── Semantic rejections that must keep firing unchanged ──────────────────


@pytest.mark.asyncio
async def test_author_mode_without_a_plan_still_rejects(mcp, auth_user):
    omitted = await _call(
        mcp, "create_request", {"title": "t", "decomposition_mode": "author"}
    )
    empty = await _call(
        mcp,
        "create_request",
        {"title": "t", "decomposition_mode": "author", "task_plan": []},
    )

    for result in (omitted, empty):
        assert "error" in result, result
        assert "requires task_plan with at least one task" in result["error"]


@pytest.mark.asyncio
async def test_executor_engine_without_a_remote_pin_still_rejects(mcp, auth_user):
    result = await _call(
        mcp,
        "create_request",
        {
            "title": "t",
            "task_plan": [
                {
                    "title": "Unpinned session",
                    "agent_type": "code",
                    "execution_config": {"executor": "engine"},
                }
            ],
        },
    )

    assert "error" in result, result
    assert "only applies to a task pinned to a remote" in result["error"]


@pytest.mark.asyncio
async def test_unknown_backend_id_still_rejects(mcp, auth_user):
    unknown = str(uuid4())

    result = await _call(
        mcp, "create_request", {"title": "t", "backend_id": unknown}
    )

    assert "error" in result, result
    assert result["error"] == f"Unknown backend: {unknown}"


@pytest.mark.asyncio
async def test_unknown_model_still_rejects(mcp, auth_user):
    result = await _call(
        mcp,
        "create_request",
        {
            "title": "t",
            "task_plan": [
                {
                    "title": "Bad model",
                    "agent_type": "code",
                    "model": "definitely-not-a-model",
                }
            ],
        },
    )

    assert "error" in result, result
    assert "Unknown model 'definitely-not-a-model'" in result["error"]


@pytest.mark.asyncio
async def test_remote_engine_entry_without_backend_or_model_still_rejects(
    mcp, remote
):
    """Native dict and JSON-text ``execution_config`` reach the same rejection.

    Failing-first for the nested form: before the coercion the JSON-text call
    died with "task_plan[0]: execution_config must be an object".
    """
    result = await _call(
        mcp,
        "create_request",
        {
            "title": "t",
            "task_plan": [
                {
                    "title": "Remote session",
                    "agent_type": "code",
                    "remote_target_id": str(remote["id"]),
                    "execution_config": {"executor": "engine"},
                }
            ],
        },
    )

    encoded = await _call(
        mcp,
        "create_request",
        {
            "title": "t",
            "task_plan": json.dumps(
                [
                    {
                        "title": "Remote session",
                        "agent_type": "code",
                        "remote_target_id": str(remote["id"]),
                        "execution_config": json.dumps({"executor": "engine"}),
                    }
                ]
            ),
        },
    )

    assert "error" in result, result
    assert "explicit backend_id" in result["error"]
    # The JSON-text spelling reaches the same semantic rejection, not a
    # pydantic argument error.
    assert encoded == result
