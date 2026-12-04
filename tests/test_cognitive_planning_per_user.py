"""Per-user cognitive planning contract.

Rewritten from the former org-wide fan-out suite. Cognitive planning is no
longer a daemon fan-out across every user with active goals: each user owns
exactly one ``cognitive_planning`` schedule row, and that row dispatches as
ordinary user-scoped work for its owner.

Tests covering behaviour that the removed fan-out implemented
(``_list_active_goal_users``, ``_run_cognitive_planning_fanout``,
``_list_memory_maintenance_users``) were deleted with the mechanism. Tests
covering behaviour that survives — request attribution, pending approval,
scoped-key memory isolation, MCP scoped request creation, goal deduplication,
and the prompt's per-user instructions — are retained/rewritten here.
"""

import json
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio

import daemon.daemon as daemon_module
from lucent.auth import set_current_user
from lucent.builtin_workflows import (
    BUILTIN_WORKFLOW_KEYS,
    build_cognitive_schedule_prompt,
    builtin_workflow_definitions,
    ensure_builtin_workflows,
)
from lucent.db import MemoryRepository, OrganizationRepository, UserRepository
from lucent.db.requests import APPROVAL_AUTO, APPROVAL_PENDING, RequestRepository

# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def prefix(db_pool):
    """Unique prefix + comprehensive cleanup for per-user fan-out tests."""
    test_id = str(uuid4())[:8]
    pfx = f"test_fanout_{test_id}_"
    yield pfx
    async with db_pool.acquire() as conn:
        # Clean in FK-safe order
        user_ids = [
            r["id"]
            for r in await conn.fetch(
                "SELECT id FROM users WHERE external_id LIKE $1", f"{pfx}%"
            )
        ]
        org_ids = [
            r["id"]
            for r in await conn.fetch(
                "SELECT id FROM organizations WHERE name LIKE $1", f"{pfx}%"
            )
        ]
        if org_ids:
            await conn.execute(
                "DELETE FROM tasks WHERE request_id IN "
                "(SELECT id FROM requests WHERE organization_id = ANY($1))",
                org_ids,
            )
            await conn.execute(
                "DELETE FROM request_memories WHERE request_id IN "
                "(SELECT id FROM requests WHERE organization_id = ANY($1))",
                org_ids,
            )
            await conn.execute(
                "DELETE FROM requests WHERE organization_id = ANY($1)", org_ids
            )
        if user_ids:
            await conn.execute(
                "DELETE FROM memory_audit_log WHERE memory_id IN "
                "(SELECT id FROM memories WHERE user_id = ANY($1))",
                user_ids,
            )
            await conn.execute(
                "DELETE FROM memory_access_log WHERE memory_id IN "
                "(SELECT id FROM memories WHERE user_id = ANY($1))",
                user_ids,
            )
            await conn.execute(
                "DELETE FROM memories WHERE user_id = ANY($1)", user_ids
            )
            await conn.execute(
                "DELETE FROM api_keys WHERE user_id = ANY($1)", user_ids
            )
            await conn.execute(
                "DELETE FROM user_groups WHERE user_id = ANY($1)", user_ids
            )
        await conn.execute(
            "DELETE FROM users WHERE external_id LIKE $1", f"{pfx}%"
        )
        await conn.execute(
            "DELETE FROM organizations WHERE name LIKE $1", f"{pfx}%"
        )


@pytest_asyncio.fixture
async def org(db_pool, prefix):
    """Create a test organization."""
    repo = OrganizationRepository(db_pool)
    return await repo.create(name=f"{prefix}org")


@pytest_asyncio.fixture
async def user_a(db_pool, org, prefix):
    """Create user A (member)."""
    repo = UserRepository(db_pool)
    return await repo.create(
        external_id=f"{prefix}user_a",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}user_a@test.com",
        display_name="User A",
        role="member",
    )


@pytest_asyncio.fixture
async def user_b(db_pool, org, prefix):
    """Create user B (member)."""
    repo = UserRepository(db_pool)
    return await repo.create(
        external_id=f"{prefix}user_b",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}user_b@test.com",
        display_name="User B",
        role="member",
    )


@pytest_asyncio.fixture
async def daemon_user(db_pool, org, prefix):
    """Create a daemon-service user (simulating the real one)."""
    repo = UserRepository(db_pool)
    return await repo.create(
        external_id=f"{prefix}daemon-service",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}daemon@test.com",
        display_name="Daemon Service",
        role="member",
    )


@pytest_asyncio.fixture
async def mem_repo(db_pool):
    return MemoryRepository(db_pool)


@pytest_asyncio.fixture
async def req_repo(db_pool):
    return RequestRepository(db_pool)


async def _create_active_goal(
    mem_repo, user, org, prefix, title="Test Goal", metadata=None
):
    """Helper to create an active goal memory for a user."""
    return await mem_repo.create(
        username=f"{prefix}{user['external_id']}",
        type="goal",
        content=f"## {title}\n\nAn active goal for testing.",
        tags=["test"],
        importance=7,
        user_id=user["id"],
        organization_id=org["id"],
        shared=False,
        metadata=metadata or {"status": "active"},
    )


# ============================================================================
# Test: Request attribution (created_by) and approval
# ============================================================================


class TestRequestAttributionAndApproval:
    """Tests that requests created via scoped keys are correctly attributed
    and require user approval."""

    @pytest.mark.asyncio
    async def test_created_by_is_scoped_user_not_daemon(
        self, db_pool, org, user_a, daemon_user, mem_repo, req_repo, prefix
    ):
        """Request created via user-scoped context has created_by = user_a,
        not the daemon-service user."""
        goal = await _create_active_goal(mem_repo, user_a, org, prefix, "User A Goal")

        # Simulate the scoped key context: memory_scope='user',
        # memory_scope_user_id=user_a → effective user_id = user_a
        req = await req_repo.create_request(
            title=f"{prefix}Scoped request for A",
            org_id=str(org["id"]),
            description="Test scoped request",
            source="cognitive",
            created_by=str(user_a["id"]),
            memory_ids=[{"id": str(goal["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )

        assert str(req["created_by"]) == str(user_a["id"])
        assert str(req["created_by"]) != str(daemon_user["id"])

    @pytest.mark.asyncio
    async def test_approval_status_is_pending(
        self, db_pool, org, user_a, mem_repo, req_repo, prefix
    ):
        """Request created with force_pending_approval=True has
        approval_status=pending_approval."""
        goal = await _create_active_goal(mem_repo, user_a, org, prefix, "Pending Goal")

        req = await req_repo.create_request(
            title=f"{prefix}Pending approval request",
            org_id=str(org["id"]),
            description="Should require approval",
            source="cognitive",
            created_by=str(user_a["id"]),
            memory_ids=[{"id": str(goal["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )

        assert req["approval_status"] == APPROVAL_PENDING

    @pytest.mark.asyncio
    async def test_approval_status_not_auto_approved_with_force(
        self, db_pool, org, user_a, req_repo, prefix
    ):
        """Even with LUCENT_AUTO_APPROVE=true, force_pending_approval overrides."""
        with patch.dict("os.environ", {"LUCENT_AUTO_APPROVE": "true"}):
            req = await req_repo.create_request(
                title=f"{prefix}Force pending despite auto-approve",
                org_id=str(org["id"]),
                description="Should still be pending",
                source="cognitive",
                created_by=str(user_a["id"]),
                force_pending_approval=True,
            )

        assert req["approval_status"] == APPROVAL_PENDING

    @pytest.mark.asyncio
    async def test_non_scoped_cognitive_request_uses_normal_approval(
        self, db_pool, org, daemon_user, req_repo, prefix
    ):
        """A cognitive request WITHOUT force_pending_approval follows
        the normal approval logic (pending unless auto-approve is set)."""
        req = await req_repo.create_request(
            title=f"{prefix}Normal cognitive request",
            org_id=str(org["id"]),
            description="Standard cognitive request",
            source="cognitive",
            created_by=str(daemon_user["id"]),
            force_pending_approval=False,
        )

        # Default LUCENT_AUTO_APPROVE is false → cognitive source requires approval
        assert req["approval_status"] == APPROVAL_PENDING


# ============================================================================
# Test: Two users with private goals get separate requests
# ============================================================================


class TestTwoUsersGetSeparateRequests:
    """Two users each with private goals → each gets their own request."""

    @pytest.mark.asyncio
    async def test_separate_requests_via_repository(
        self, db_pool, org, user_a, user_b, mem_repo, req_repo, prefix
    ):
        """Simulates the fan-out at the repository level: creating a request
        per user for their goal results in distinct requests."""
        goal_a = await _create_active_goal(
            mem_repo, user_a, org, prefix, "Private Goal A"
        )
        goal_b = await _create_active_goal(
            mem_repo, user_b, org, prefix, "Private Goal B"
        )

        req_a = await req_repo.create_request(
            title=f"{prefix}Plan for User A",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_a["id"]),
            memory_ids=[{"id": str(goal_a["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )
        req_b = await req_repo.create_request(
            title=f"{prefix}Plan for User B",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_b["id"]),
            memory_ids=[{"id": str(goal_b["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )

        # Each user gets their own request
        assert req_a["id"] != req_b["id"]
        assert str(req_a["created_by"]) == str(user_a["id"])
        assert str(req_b["created_by"]) == str(user_b["id"])
        # Both require approval
        assert req_a["approval_status"] == APPROVAL_PENDING
        assert req_b["approval_status"] == APPROVAL_PENDING


# ============================================================================
# Test: Scoped key isolation
# ============================================================================


class TestScopedKeyIsolation:
    """Verify that user-scoped memory access prevents cross-user visibility."""

    @pytest.mark.asyncio
    async def test_user_a_cannot_see_user_b_private_memories(
        self, db_pool, org, user_a, user_b, mem_repo, prefix
    ):
        """User A's scoped search cannot see User B's private goal."""
        await _create_active_goal(mem_repo, user_b, org, prefix, "Secret Goal B")

        # Search as user A with memory_scope='user' — should NOT see user B's goal
        results = await mem_repo.search(
            type="goal",
            requesting_user_id=user_a["id"],
            requesting_org_id=org["id"],
            memory_scope="user",
            limit=50,
        )

        result_user_ids = {
            str(m["user_id"]) for m in results["memories"]
        }
        assert str(user_b["id"]) not in result_user_ids

    @pytest.mark.asyncio
    async def test_user_a_sees_own_goals_only(
        self, db_pool, org, user_a, user_b, mem_repo, prefix
    ):
        """User A's scoped search sees only their own goals."""
        await _create_active_goal(mem_repo, user_a, org, prefix, "My Goal A")
        await _create_active_goal(mem_repo, user_b, org, prefix, "My Goal B")

        results = await mem_repo.search(
            type="goal",
            requesting_user_id=user_a["id"],
            requesting_org_id=org["id"],
            memory_scope="user",
            limit=50,
        )

        for m in results["memories"]:
            assert str(m["user_id"]) == str(user_a["id"]), (
                f"User A's scoped search returned a memory owned by {m['user_id']}"
            )

    @pytest.mark.asyncio
    async def test_user_b_sees_own_goals_only(
        self, db_pool, org, user_a, user_b, mem_repo, prefix
    ):
        """User B's scoped search sees only their own goals."""
        await _create_active_goal(mem_repo, user_a, org, prefix, "My Goal A")
        await _create_active_goal(mem_repo, user_b, org, prefix, "My Goal B")

        results = await mem_repo.search(
            type="goal",
            requesting_user_id=user_b["id"],
            requesting_org_id=org["id"],
            memory_scope="user",
            limit=50,
        )

        for m in results["memories"]:
            assert str(m["user_id"]) == str(user_b["id"]), (
                f"User B's scoped search returned a memory owned by {m['user_id']}"
            )

    @pytest.mark.asyncio
    async def test_scoped_request_attribution_cannot_cross_users(
        self, db_pool, org, user_a, user_b, req_repo, prefix
    ):
        """A request created with created_by=user_a cannot claim user_b's identity.
        The repository sets created_by from whatever the caller provides — the
        security boundary is that the scoped key resolves to the correct user_id
        upstream in _get_current_user_context()."""
        req = await req_repo.create_request(
            title=f"{prefix}A request for A",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_a["id"]),
            force_pending_approval=True,
        )
        # created_by should be user A, not user B
        assert str(req["created_by"]) == str(user_a["id"])
        assert str(req["created_by"]) != str(user_b["id"])


# ============================================================================
# Test: MCP tool layer — create_request with scoped context
# ============================================================================


class TestMCPScopedRequestCreation:
    """Tests that the MCP create_request tool correctly uses memory_scope
    to set force_pending_approval and created_by."""

    @pytest.mark.asyncio
    async def test_scoped_user_context_forces_pending_approval(
        self, db_pool, org, user_a, mem_repo, req_repo, prefix
    ):
        """When set_current_user has memory_scope='user', the MCP create_request
        tool should create a request with force_pending_approval=True."""
        from mcp.server import MCPServer as FastMCP

        from lucent.tools.requests import register_request_tools

        goal = await _create_active_goal(mem_repo, user_a, org, prefix, "MCP Goal")

        mcp = FastMCP("test")
        register_request_tools(mcp)

        # Set auth context with memory_scope='user' — simulating a scoped key
        set_current_user(
            {
                "id": user_a["id"],
                "organization_id": org["id"],
                "role": "member",
                "display_name": "User A",
                "email": "a@test.com",
                "memory_scope": "user",
                "memory_scope_user_id": user_a["id"],
            }
        )

        try:
            result_text = await mcp._tool_manager.call_tool(
                "create_request",
                {
                    "title": f"{prefix}MCP scoped request",
                    "description": "Created via MCP with scoped key",
                    "source": "cognitive",
                    "goal_id": str(goal["id"]),
                },
                None,
            )
            result = json.loads(result_text)
            request_id = result["id"]

            # Verify via repository — the MCP tool returns a slim response,
            # so we check the full DB row for approval_status and created_by
            async with db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT created_by, approval_status FROM requests WHERE id = $1",
                    __import__("uuid").UUID(request_id),
                )
            assert row is not None
            assert str(row["created_by"]) == str(user_a["id"])
            assert row["approval_status"] == APPROVAL_PENDING
        finally:
            set_current_user(None)

    @pytest.mark.asyncio
    async def test_unscoped_context_does_not_force_pending(
        self, db_pool, org, user_a, req_repo, prefix
    ):
        """When set_current_user has no memory_scope, the MCP create_request
        tool should not force pending_approval (uses normal logic)."""
        from mcp.server import MCPServer as FastMCP

        from lucent.tools.requests import register_request_tools

        mcp = FastMCP("test")
        register_request_tools(mcp)

        # No memory_scope set — normal user context
        set_current_user(
            {
                "id": user_a["id"],
                "organization_id": org["id"],
                "role": "member",
                "display_name": "User A",
                "email": "a@test.com",
            }
        )

        try:
            result_text = await mcp._tool_manager.call_tool(
                "create_request",
                {
                    "title": f"{prefix}Normal request",
                    "description": "Created without scoping",
                    "source": "user",
                },
                None,
            )
            result = json.loads(result_text)
            request_id = result["id"]

            # Verify via repository
            async with db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT approval_status FROM requests WHERE id = $1",
                    __import__("uuid").UUID(request_id),
                )
            assert row is not None
            # User-sourced requests are auto-approved
            assert row["approval_status"] == APPROVAL_AUTO
        finally:
            set_current_user(None)


# ============================================================================
# Test: Prompt construction (per-user)
# ============================================================================


class TestPerUserPromptConstruction:
    """The prompt seeded for every user describes the per-user model."""

    def test_prompt_is_scoped_to_this_user(self):
        prompt = build_cognitive_schedule_prompt()
        lowered = prompt.lower()
        assert "per-user scope" in lowered or "scoped to this user" in lowered
        assert "goal_id" in prompt
        assert "search_memories" in prompt
        # The removed fan-out must not be presented as an active mechanism.
        plain = lowered.replace("**", "")
        assert "you do not enumerate users" in plain
        assert "fan out across users" in lowered

    def test_prompt_forbids_task_creation_in_planning(self):
        prompt = build_cognitive_schedule_prompt()
        assert "do not create tasks" in prompt.lower()


# ============================================================================
# Test: Deduplication still works with per-user requests
# ============================================================================


class TestDeduplication:
    """Verify that goal_id deduplication works for per-user requests."""

    @pytest.mark.asyncio
    async def test_duplicate_request_returns_existing(
        self, db_pool, org, user_a, mem_repo, req_repo, prefix
    ):
        """Creating a second request for the same goal_id returns the existing one."""
        goal = await _create_active_goal(mem_repo, user_a, org, prefix, "Dedup Goal")

        req1 = await req_repo.create_request(
            title=f"{prefix}First request",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_a["id"]),
            memory_ids=[{"id": str(goal["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )
        req2 = await req_repo.create_request(
            title=f"{prefix}Duplicate request",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_a["id"]),
            memory_ids=[{"id": str(goal["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )

        # Dedup returns the same request
        assert req1["id"] == req2["id"]

    @pytest.mark.asyncio
    async def test_different_users_same_shared_goal_deduplicates(
        self, db_pool, org, user_a, user_b, mem_repo, req_repo, prefix
    ):
        """If a shared goal already has an active request from user A,
        user B's request for the same goal returns the existing one."""
        # Create a shared goal (both users can see it)
        goal = await mem_repo.create(
            username=f"{prefix}user_a",
            type="goal",
            content="## Shared Goal\n\nShared across users.",
            tags=["test"],
            importance=7,
            user_id=user_a["id"],
            organization_id=org["id"],
            shared=True,
            metadata={"status": "active"},
        )

        req_a = await req_repo.create_request(
            title=f"{prefix}Plan from A",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_a["id"]),
            memory_ids=[{"id": str(goal["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )
        req_b = await req_repo.create_request(
            title=f"{prefix}Plan from B",
            org_id=str(org["id"]),
            source="cognitive",
            created_by=str(user_b["id"]),
            memory_ids=[{"id": str(goal["id"]), "relation": "goal"}],
            force_pending_approval=True,
        )

        # Dedup returns the same request
        assert req_a["id"] == req_b["id"]

# ============================================================================
# Test: Per-user built-in contract replaces the removed fan-out
# ============================================================================


class TestPerUserBuiltinContract:
    def test_cognitive_planning_is_a_per_user_builtin(self):
        definitions = builtin_workflow_definitions(
            "00000000-0000-0000-0000-000000000001"
        )
        by_key = {definition.key: definition for definition in definitions}

        assert "cognitive_planning" in BUILTIN_WORKFLOW_KEYS
        cognitive = by_key["cognitive_planning"]
        assert cognitive.title == "Cognitive Planning"
        assert cognitive.schedule_type == "interval"
        assert cognitive.prompt_path == "daemon/prompts/cognitive.md"
        # Per-user built-ins have no org-global/system sentinel.
        assert cognitive.interval_seconds and cognitive.interval_seconds > 0

    @pytest.mark.asyncio
    async def test_seeder_refuses_an_unscoped_user(self):
        # There is no org-wide seeding path: a missing user is a programming
        # error, not an invitation to write one shared row.
        with pytest.raises(ValueError):
            await ensure_builtin_workflows(
                "00000000-0000-0000-0000-000000000001", None
            )

    def test_fanout_surface_is_gone(self):
        for removed in (
            "_list_active_goal_users",
            "_run_cognitive_planning_fanout",
            "_list_memory_maintenance_users",
        ):
            assert not hasattr(daemon_module, removed), (
                f"{removed} was removed with the org-wide fan-out; if it is "
                "back, cognitive planning is no longer per-user."
            )
