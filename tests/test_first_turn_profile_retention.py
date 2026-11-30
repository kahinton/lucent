"""Prove a first chat turn's stated profile facts land in the user's own profile.

Application code does not extract profile facts itself. The default chat persona
is the built-in ``lucent`` agent, which instructs the model to retain durable,
user-stated facts by updating the account-linked individual memory. The memory
surface enforces the rest of the contract: the existing profile (with its id)
is delivered in Active User Context, ``create_memory(type="individual")`` is
refused so a second profile cannot be created, and ``update_memory`` is
owner-scoped.

These integration tests exercise those real components against the isolated
test database. Model compliance itself is non-deterministic; what is proven
here is that every deterministic boundary retains the facts in the one existing
profile, preserves prior content, and cannot touch another user's memory.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest_asyncio
from mcp.server import MCPServer as FastMCP

from lucent.auth import set_current_user
from lucent.db import UserRepository
from lucent.db.definitions import (
    DefinitionRepository,
    get_authorized_definitions_pool,
)
from lucent.db.pool import scoped_acquire_on
from lucent.tools.memories import register_tools

# A first-turn self-description of the shape the intro invites.
DANA_MESSAGE = (
    "I'm Dana, I run platform engineering, I live in Neovim and hate long "
    "status meetings"
)
DANA_FACTS = ("Dana", "platform engineering", "Neovim", "status meetings")
FOLLOW_UP_FACT = "I prefer written updates over calls"


@pytest_asyncio.fixture
async def mcp_tools(db_pool):
    """A FastMCP instance with the real memory tools registered."""
    mcp = FastMCP("profile-retention-test")
    register_tools(mcp)
    return mcp


@pytest_asyncio.fixture
async def dana_auth(test_user):
    """Authenticate the memory tools as the speaking user."""
    set_current_user(
        {
            "id": test_user["id"],
            "organization_id": test_user["organization_id"],
            "role": "member",
            "display_name": test_user.get("display_name"),
            "email": test_user.get("email"),
        }
    )
    yield test_user
    set_current_user(None)


async def _call(mcp, tool_name: str, args: dict | None = None) -> dict:
    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


async def _profile(pool, user):
    return await UserRepository(pool).get_individual_memory_for_user(
        user["id"], organization_id=user["organization_id"]
    )


async def _individual_count(pool, user) -> int:
    async with scoped_acquire_on(
        pool,
        user_id=str(user["id"]),
        organization_id=str(user["organization_id"]),
    ) as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM memories "
            "WHERE type = 'individual' AND user_id = $1 AND deleted_at IS NULL",
            user["id"],
        )


def _stable_profile(memory) -> str:
    """Stored profile fields that user activity must not change."""
    return json.dumps(
        {
            "id": str(memory["id"]),
            "user_id": str(memory["user_id"]),
            "content": memory["content"],
            "metadata": memory["metadata"],
            "tags": list(memory["tags"]),
            "importance": memory["importance"],
            "updated_at": memory["updated_at"].isoformat(),
            "deleted_at": memory["deleted_at"],
        },
        sort_keys=True,
        default=str,
    )


async def test_default_persona_instructs_capture_into_existing_profile(
    db_pool, test_organization, test_user
):
    """A fresh org's default chat persona carries the capture contract.

    The persona is the built-in ``lucent`` agent; ``_load_default_chat_agent``
    resolves it through the clearance gate, so this also proves a new user can
    actually reach it on their first turn.
    """
    org_id = str(test_organization["id"])
    github = Path(__file__).resolve().parents[1] / ".github"
    repo = DefinitionRepository(db_pool)
    await repo.sync_built_in_skills(org_id, str(github / "skills"))
    await repo.sync_built_in_agents(org_id, str(github / "agents" / "definitions"))
    try:
        authorized = await get_authorized_definitions_pool(
            db_pool,
            {"id": str(test_user["id"]), "organization_id": org_id},
        )
        accessible = await DefinitionRepository(
            authorized
        ).list_agents_accessible_by(
            str(test_user["id"]), org_id, status="active", limit=200
        )
        names = {agent["name"] for agent in accessible["items"]}
        assert "lucent" in names, "default chat persona must resolve for a new user"

        agent = next(a for a in accessible["items"] if a["name"] == "lucent")
        content = agent["content"]
        assert "Individual Profile Enrichment" in content
        assert "preferred name" in content
        assert "Preserve useful existing details" in content
        assert "creating a second individual memory" in content
        assert "Do not infer personal facts" in content
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM agent_skills WHERE agent_id IN "
                "(SELECT id FROM agent_definitions WHERE organization_id = $1)",
                org_id,
            )
            await conn.execute(
                "DELETE FROM agent_definitions WHERE organization_id = $1", org_id
            )
            await conn.execute(
                "DELETE FROM skill_definitions WHERE organization_id = $1", org_id
            )


async def test_chat_context_delivers_the_existing_profile(db_pool, test_user):
    """Active User Context carries the existing profile and its id to the model."""
    from lucent.api.routers.chat import _render_active_user_context

    profile = await _profile(db_pool, test_user)
    assert profile is not None
    assert profile["type"] == "individual"

    context = await _render_active_user_context(
        {
            "id": test_user["id"],
            "organization_id": test_user["organization_id"],
            "display_name": test_user.get("display_name"),
            "role": "member",
            "email": test_user.get("email"),
        },
        db_pool,
    )
    assert str(profile["id"]) in context
    assert profile["content"] in context


async def test_first_turn_facts_land_in_the_existing_profile(
    db_pool, mcp_tools, test_user, dana_auth
):
    """Append-first capture writes the stated facts into the one profile."""
    before = await _profile(db_pool, test_user)
    assert before is not None

    # The persona instructs append-first capture: keep what the profile already
    # holds, add the new durable facts, update the existing record.
    new_content = f"{before['content']}\n\n## Profile\n{DANA_MESSAGE}"
    result = await _call(
        mcp_tools,
        "update_memory",
        {"memory_id": str(before["id"]), "content": new_content},
    )

    assert "error" not in result, result
    assert result["id"] == str(before["id"])

    after = await _profile(db_pool, test_user)
    assert after["id"] == before["id"]
    assert before["content"] in after["content"], "existing profile content lost"
    for stated_fact in DANA_FACTS:
        assert stated_fact in after["content"]

    assert await _individual_count(db_pool, test_user) == 1


async def test_follow_up_turn_updates_same_profile_without_duplicate(
    db_pool, mcp_tools, test_user, dana_auth
):
    """A later turn extends the same record; no second profile appears."""
    first = await _profile(db_pool, test_user)
    await _call(
        mcp_tools,
        "update_memory",
        {
            "memory_id": str(first["id"]),
            "content": f"{first['content']}\n\n## Profile\n{DANA_MESSAGE}",
        },
    )

    second = await _profile(db_pool, test_user)
    result = await _call(
        mcp_tools,
        "update_memory",
        {
            "memory_id": str(second["id"]),
            "content": f"{second['content']}\n\n{FOLLOW_UP_FACT}",
        },
    )

    assert "error" not in result, result
    assert result["id"] == str(first["id"])

    final = await _profile(db_pool, test_user)
    assert final["id"] == first["id"]
    for expected in (*DANA_FACTS, FOLLOW_UP_FACT):
        assert expected in final["content"]
    assert await _individual_count(db_pool, test_user) == 1


async def test_capture_is_scoped_to_the_speaking_user(
    db_pool, mcp_tools, test_user, dana_auth, clean_test_data
):
    """One user's capture leaves another user's profile byte-identical."""
    other = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}other",
        provider="local",
        organization_id=test_user["organization_id"],
        email=f"{clean_test_data}other@test.com",
        display_name=f"{clean_test_data}Other User",
    )
    other_before = await _profile(db_pool, other)
    assert other_before is not None
    snapshot = _stable_profile(other_before)

    mine = await _profile(db_pool, test_user)
    result = await _call(
        mcp_tools,
        "update_memory",
        {
            "memory_id": str(mine["id"]),
            "content": f"{mine['content']}\n\n## Profile\n{DANA_MESSAGE}",
        },
    )
    assert "error" not in result, result

    other_after = await _profile(db_pool, other)
    assert _stable_profile(other_after) == snapshot
    assert other_after["id"] != mine["id"]
    for stated_fact in DANA_FACTS:
        assert stated_fact not in other_after["content"]


async def test_individual_profile_cannot_be_created_twice(mcp_tools, dana_auth):
    """The only writable path is updating the account-linked record."""
    result = await _call(
        mcp_tools,
        "create_memory",
        {"type": "individual", "content": "a second, duplicate profile"},
    )
    assert "error" in result
    assert "automatically created" in result["error"]
