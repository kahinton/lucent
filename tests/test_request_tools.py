"""Tests for MCP tools in src/lucent/tools/requests.py.

Covers: create_request, create_task, log_task_event, link_task_memory,
get_request_details, list_pending_requests, list_pending_tasks.
Tests auth context enforcement, JSON serialization, and error handling.
"""

import json
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from mcp.server import MCPServer as FastMCP
from mcp.server.mcpserver.exceptions import ToolError

from lucent.auth import set_current_user
from lucent.db import UserRepository
from lucent.db.requests import RequestRepository
from lucent.settings import clear_runtime_setting_cache, set_runtime_setting_cache
from lucent.tools import requests as requests_module
from lucent.tools.requests import register_request_tools

# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def mcp(db_pool):
    """Create a FastMCP instance with request tools registered."""
    m = FastMCP("test")
    register_request_tools(m)
    return m


@pytest_asyncio.fixture
async def auth_user(test_user):
    """Set auth context to the test user."""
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


@pytest_asyncio.fixture
async def available_model(db_pool, test_user):
    """An enabled model the test user can see.

    Migration 131 made models default-no-access (and the catalog's
    provider-discovered rows are org-less + disabled), so the fixture pins
    the model to the test organization, enables it, and files the explicit
    org-read clearance the models grant UI writes. Teardown restores the
    prior row exactly.
    """
    from lucent.db.models import ModelRepository
    from lucent.model_registry import MODELS

    # Explicit catalog entry — do NOT use list_models() here: with the
    # per-test pristine registry (conftest), module state is never polluted
    # by earlier tests' DB loads, and a DB load against a fresh test database
    # can still be empty at fixture time. MODELS is import-time static.
    model = MODELS[0]
    repo = ModelRepository(db_pool)
    existing = await repo.get_model(model.id)
    # Catalog rows seeded by other tests carry organization_id NULL — guard
    # against the None (stringified "None" would explode UUID() at teardown).
    existing_org = existing["organization_id"] if existing else None
    prior_org = str(existing_org) if existing_org is not None else None
    prior_enabled = existing["is_enabled"] if existing else None
    if not existing:
        await repo.create_model(
            model.id,
            model.provider,
            model.name,
            category=model.category,
            supports_tools=model.supports_tools,
            org_id=str(test_user["organization_id"]),
        )
    org_uuid = UUID(str(test_user["organization_id"]))
    await db_pool.execute(
        "UPDATE models SET organization_id = $2, is_enabled = true WHERE id = $1",
        model.id,
        org_uuid,
    )
    await db_pool.execute(
        """
        INSERT INTO auth_clearances
            (auth_id, role, principal_type, principal_id, granted_by)
        SELECT m.auth_id, 'read', 'org', m.organization_id, $3
        FROM models m WHERE m.id = $1 AND m.organization_id = $2
        ON CONFLICT DO NOTHING
        """,
        model.id,
        org_uuid,
        UUID(str(test_user["id"])),
    )
    yield model
    await db_pool.execute(
        """
        DELETE FROM auth_clearances acl USING models m
        WHERE acl.auth_id = m.auth_id AND m.id = $1
          AND acl.principal_type = 'org'
        """,
        model.id,
    )
    if existing:
        await db_pool.execute(
            "UPDATE models SET organization_id = $2, is_enabled = $3 WHERE id = $1",
            model.id,
            UUID(prior_org) if prior_org else None,
            prior_enabled,
        )
    else:
        await db_pool.execute("DELETE FROM models WHERE id = $1", model.id)
    if existing:
        await repo.update_model(
            model.id,
            is_enabled=existing["is_enabled"],
            organization_id=(
                str(existing["organization_id"])
                if existing["organization_id"]
                else None
            ),
            owner_user_id=(
                str(existing["owner_user_id"]) if existing["owner_user_id"] else None
            ),
            owner_group_id=(
                str(existing["owner_group_id"]) if existing["owner_group_id"] else None
            ),
        )
    else:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM models WHERE id = $1", model.id)


@pytest_asyncio.fixture
async def other_auth_user(db_pool, other_org, clean_test_data):
    """Set auth context to a user in a different organization."""
    from lucent.db import UserRepository

    prefix = clean_test_data
    repo = UserRepository(db_pool)
    user = await repo.create(
        external_id=f"{prefix}other_user",
        provider="local",
        organization_id=other_org["id"],
        email=f"{prefix}other_user@test.com",
        display_name=f"{prefix}Other User",
    )
    set_current_user(
        {
            "id": user["id"],
            "organization_id": user["organization_id"],
            "role": "member",
            "display_name": user["display_name"],
            "email": user["email"],
        }
    )
    yield user
    set_current_user(None)


@pytest_asyncio.fixture
async def repo(db_pool):
    return RequestRepository(db_pool)


@pytest_asyncio.fixture
async def other_org(db_pool, clean_test_data):
    """Create a second organization for cross-org isolation tests."""
    from lucent.db import OrganizationRepository

    prefix = clean_test_data
    org_repo = OrganizationRepository(db_pool)
    return await org_repo.create(name=f"{prefix}other_org")


@pytest_asyncio.fixture(autouse=True)
async def cleanup_requests(db_pool, test_organization):
    """Clean up request tracking data after each test."""
    yield
    org_id = test_organization["id"]
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM requests WHERE organization_id = $1", org_id)
        await conn.execute("DELETE FROM agent_definitions WHERE organization_id = $1", org_id)


async def _call(mcp, tool_name: str, args: dict | None = None) -> dict | list:
    """Call an MCP tool and parse the JSON response."""
    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


async def _raw_call(mcp, tool_name: str, args: dict | None = None) -> str:
    """Call an MCP tool and return the exact serialized result string.

    The MCP client transport frames this string as one SSE event, so its
    encoded length is the number the frame limit is applied to.
    """
    return await mcp._tool_manager.call_tool(tool_name, args or {}, None)


_GATE_CONTRACT = {
    "json_schema": {
        "type": "object",
        "required": ["should_act"],
        "properties": {"should_act": {"type": "boolean"}},
    },
    "gate": {"path": "should_act", "stop_value": False, "action": "stop_flow"},
}


def _stored_contract(task):
    stored = task["output_contract"]
    return json.loads(stored) if isinstance(stored, str) else stored


# ============================================================================
# create_request
# ============================================================================


class TestCreateRequest:
    @pytest.mark.asyncio
    async def test_create_basic(self, mcp, auth_user):
        result = await _call(mcp, "create_request", {"title": "Test Request"})
        assert "id" in result
        assert result["title"] == "Test Request"
        assert result["status"] == "pending"

    @pytest.mark.asyncio
    async def test_create_with_all_fields(self, mcp, auth_user):
        result = await _call(
            mcp,
            "create_request",
            {
                "title": "Full Request",
                "description": "A detailed description",
                "source": "user",
            },
        )
        assert result["title"] == "Full Request"
        assert result["status"] == "pending"

    @pytest.mark.asyncio
    async def test_no_auth_returns_error(self, mcp, test_user):
        """Without auth context, should return org error."""
        set_current_user(None)
        result = await _call(mcp, "create_request", {"title": "No Auth"})
        assert "error" in result


# ============================================================================
# create_task
# ============================================================================


class TestCreateTask:
    _UPSERT_AGENT_DEFINITION_SQL = (
        "INSERT INTO agent_definitions "
        "(name, organization_id, content, status, owner_user_id) "
        "VALUES ($1, $2, $3, 'active', $4) "
        "ON CONFLICT (name, organization_id) DO UPDATE SET "
        "status = 'active', owner_user_id = EXCLUDED.owner_user_id"
    )

    @pytest_asyncio.fixture
    async def request_id(self, mcp, auth_user):
        result = await _call(mcp, "create_request", {"title": "Parent Request"})
        return result["id"]

    @pytest.mark.asyncio
    async def test_create_basic_task(self, mcp, auth_user, request_id, db_pool):
        # Need an active agent definition for validation
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                auth_user["organization_id"],
                "test definition",
                auth_user["id"],
            )

        result = await _call(
            mcp,
            "create_task",
            {"request_id": request_id, "title": "Test Task", "agent_type": "code"},
        )
        assert "id" in result
        assert result["title"] == "Test Task"
        assert result["agent_type"] == "code"
        assert result["status"] == "pending"
        assert result["sandboxes_enabled"] is True
        assert result["custom_tooling_enabled"] is True

    @pytest.mark.asyncio
    async def test_sandbox_task_reports_org_capability_disabled(
        self, mcp, auth_user, request_id
    ):
        org_id = str(auth_user["organization_id"])
        set_runtime_setting_cache(org_id, "features.sandboxes_enabled", False)
        try:
            result = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request_id,
                    "title": "Disabled Sandbox Task",
                    "sandbox_template_id": str(uuid4()),
                },
            )
        finally:
            clear_runtime_setting_cache(org_id)

        assert result["code"] == 409
        assert result["sandboxes_enabled"] is False
        assert result["custom_tooling_enabled"] is False
        assert "features.sandboxes_enabled" in result["error"]

    @pytest.mark.asyncio
    async def test_invalid_agent_type(self, mcp, auth_user, request_id):
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Bad Agent",
                "agent_type": "nonexistent_agent_xyz",
            },
        )
        assert "error" in result
        assert "nonexistent_agent_xyz" in result["error"]

    @pytest.mark.asyncio
    async def test_inaccessible_agent_type_rejected(self, mcp, auth_user, request_id, db_pool):
        user_repo = UserRepository(db_pool)
        other = await user_repo.create(
            external_id=f"request-tool-other-{uuid4()}",
            provider="local",
            organization_id=auth_user["organization_id"],
            email=f"request-tool-other-{uuid4()}@test.com",
            display_name="Other User",
            role="member",
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "private-code",
                auth_user["organization_id"],
                "private definition",
                other["id"],
            )

        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Private Agent Task",
                "agent_type": "private-code",
            },
        )

        assert "error" in result
        assert "private-code" in result["error"]

    @pytest.mark.asyncio
    async def test_with_model(
        self, mcp, auth_user, request_id, db_pool, monkeypatch, available_model
    ):
        """A granted, enabled model from the registry is accepted in strict mode."""
        from lucent import model_registry

        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.setattr(
            model_registry, "_MODEL_BY_ID", {available_model.id: available_model}
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                auth_user["organization_id"],
                "test definition",
                auth_user["id"],
            )
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "With Model",
                "agent_type": "code",
                "model": available_model.id,
            },
        )
        assert "id" in result
        assert result["model"] == available_model.id

    @pytest.mark.asyncio
    async def test_unknown_model_rejected(self, mcp, auth_user, request_id, db_pool):
        """Unknown model ID is rejected with helpful error message."""
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                auth_user["organization_id"],
                "test definition",
                auth_user["id"],
            )
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Bad Model",
                "agent_type": "code",
                "model": "totally-fake-model-xyz",
            },
        )
        assert "error" in result
        assert "Unknown model" in result["error"]
        assert "list_available_models" in result["error"]
        set_current_user(None)
        result = await _call(
            mcp,
            "create_task",
            {"request_id": "fake-id", "title": "No Auth"},
        )
        assert "error" in result

    @pytest.mark.asyncio
    async def test_negative_sequence_order_rejected(self, mcp, auth_user, request_id):
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Negative Seq",
                "sequence_order": -1,
            },
        )
        assert "error" in result
        assert "sequence_order" in result["error"]

    @pytest.mark.asyncio
    async def test_sequence_order_zero_accepted(self, mcp, auth_user, request_id, db_pool):
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                auth_user["organization_id"],
                "test definition",
                auth_user["id"],
            )
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Zero Seq",
                "agent_type": "code",
                "sequence_order": 0,
            },
        )
        assert "id" in result

    @pytest.mark.asyncio
    async def test_create_task_inherits_requesting_user_id(
        self, mcp, auth_user, request_id, db_pool
    ):
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                auth_user["organization_id"],
                "test definition",
                auth_user["id"],
            )
        result = await _call(
            mcp,
            "create_task",
            {"request_id": request_id, "title": "Trace requester", "agent_type": "code"},
        )
        assert "id" in result
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT requesting_user_id FROM tasks WHERE id = $1",
                result["id"],
            )
        assert row is not None
        assert row["requesting_user_id"] == auth_user["id"]

    @pytest.mark.asyncio
    async def test_repository_rejects_plaintext_task_sandbox_secret(
        self, repo, test_organization,
    ):
        request = await repo.create_request(
            title="Reject plaintext task secret",
            org_id=str(test_organization["id"]),
        )
        with pytest.raises(ValueError, match="API_TOKEN.*secret:// or credential://"):
            await repo.create_task(
                request_id=str(request["id"]),
                title="Unsafe sandbox task",
                org_id=str(test_organization["id"]),
                sandbox_config={"env_vars": {"API_TOKEN": "plaintext-token"}},
            )


# ============================================================================
# list_sandbox_templates
# ============================================================================


class TestListSandboxTemplates:
    """The non-admin/planner path must return lists, not repository envelopes.

    ``list_templates_accessible_by`` returns a pagination dict, while the
    admin branch's ``list_proposed`` returns a plain list. The handler used
    to iterate both as lists, so every non-admin call raised
    ``TypeError: string indices must be integers, not 'str'``.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def clean_sandbox_templates(self, db_pool, auth_user):
        """Delete templates before the shared teardown removes their creator."""
        yield
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM sandbox_templates WHERE organization_id = $1",
                auth_user["organization_id"],
            )

    @pytest.mark.asyncio
    async def test_member_with_no_templates_returns_empty_lists(
        self, mcp, auth_user
    ):
        result = await _call(mcp, "list_sandbox_templates")
        assert result["approved"] == []
        assert result["proposed_pending_review"] == []
        assert result["sandboxes_enabled"] is True

    @pytest.mark.asyncio
    async def test_member_sees_approved_template_fields(
        self, mcp, auth_user, db_pool
    ):
        from lucent.db.sandbox_template import SandboxTemplateRepository

        repo = SandboxTemplateRepository(db_pool)
        created = await repo.create(
            name="member-visible-template",
            organization_id=str(auth_user["organization_id"]),
            description="A template the member can plan with",
            image="lucent-sandbox:base",
            scope="instance",
            owner_user_id=str(auth_user["id"]),
            created_by=str(auth_user["id"]),
        )

        result = await _call(mcp, "list_sandbox_templates")
        matches = [
            t for t in result["approved"] if t["name"] == "member-visible-template"
        ]
        assert len(matches) == 1
        template = matches[0]
        assert template["id"] == str(created["id"])
        assert template["image"] == "lucent-sandbox:base"
        assert template["description"] == "A template the member can plan with"
        assert result["proposed_pending_review"] == []

    @pytest.mark.asyncio
    async def test_owner_still_sees_approved_and_proposed_lists(
        self, mcp, auth_user, db_pool
    ):
        from lucent.db.sandbox_template import SandboxTemplateRepository

        set_current_user(
            {
                "id": auth_user["id"],
                "organization_id": auth_user["organization_id"],
                "role": "owner",
                "display_name": "Test User",
                "email": "test@test.com",
            }
        )
        org_id = str(auth_user["organization_id"])
        repo = SandboxTemplateRepository(db_pool)
        approved = await repo.create(
            name="owner-approved-template",
            organization_id=org_id,
            description="Approved",
            scope="instance",
            owner_user_id=str(auth_user["id"]),
            created_by=str(auth_user["id"]),
        )
        proposed = await repo.create(
            name="owner-proposed-template",
            organization_id=org_id,
            description="Awaiting review",
            scope="instance",
            status="proposed",
            proposed_by=str(auth_user["id"]),
            created_by=str(auth_user["id"]),
        )

        result = await _call(mcp, "list_sandbox_templates")
        assert [t["id"] for t in result["approved"]] == [str(approved["id"])]
        assert [t["id"] for t in result["proposed_pending_review"]] == [
            str(proposed["id"])
        ]


# ============================================================================
# log_task_event
# ============================================================================


class TestLogTaskEvent:
    @pytest.fixture(autouse=True)
    def clear_lineage_context(self):
        """Start each case with no session-bound task or key, then clean up."""
        from lucent.auth import set_current_api_key_info
        from lucent.llm.context import clear_llm_context

        clear_llm_context()
        set_current_api_key_info(None)
        yield
        clear_llm_context()
        set_current_api_key_info(None)

    @pytest_asyncio.fixture
    async def task_id(self, mcp, auth_user, repo, test_organization, db_pool):
        # created_by is required: a request with no owner is a system request,
        # visible only to admins/owners, so a member could not log events on it.
        req = await repo.create_request(
            title="Event Test Request",
            org_id=str(test_organization["id"]),
            created_by=str(auth_user["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Event Test Task",
            org_id=str(test_organization["id"]),
        )
        return str(task["id"])

    @pytest.mark.asyncio
    async def test_log_event(self, mcp, auth_user, task_id):
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": task_id, "event_type": "progress", "detail": "50% done"},
        )
        assert "id" in result
        assert result["event_type"] == "progress"

    @pytest.mark.asyncio
    async def test_log_event_minimal(self, mcp, auth_user, task_id):
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": task_id, "event_type": "info"},
        )
        assert result["event_type"] == "info"

    @pytest.mark.asyncio
    async def test_log_event_rejects_cross_org_task(self, mcp, other_auth_user, task_id):
        set_current_user(
            {
                "id": other_auth_user["id"],
                "organization_id": other_auth_user["organization_id"],
                "role": "member",
                "display_name": other_auth_user["display_name"],
                "email": other_auth_user["email"],
            }
        )
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": task_id, "event_type": "progress", "detail": "cross-org attempt"},
        )
        # Still refused: the id names nothing in the caller's organization, and
        # the reason says so instead of the old bare "Task not found".
        assert "id" not in result
        assert task_id in result["error"]
        assert "not any task, request, memory, or event" in result["error"]

    @pytest.mark.asyncio
    async def test_log_event_rejects_request_id_with_cause(
        self, mcp, auth_user, repo, test_organization,
    ):
        req = await repo.create_request(
            title="Identifier type request",
            org_id=str(test_organization["id"]),
            created_by=str(auth_user["id"]),
        )
        request_id = str(req["id"])
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": request_id, "event_type": "progress"},
        )
        assert "id" not in result
        assert request_id in result["error"]
        assert "is a request id, not a task id" in result["error"]

    @pytest.mark.asyncio
    async def test_log_event_rejects_memory_id_with_cause(
        self, mcp, auth_user, test_memory,
    ):
        memory_id = str(test_memory["id"])
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": memory_id, "event_type": "progress"},
        )
        assert "id" not in result
        assert memory_id in result["error"]
        assert "is a memory id, not a task id" in result["error"]

    @pytest.mark.asyncio
    async def test_log_event_rejects_unknown_id_with_cause(self, mcp, auth_user):
        unknown_id = str(uuid4())
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": unknown_id, "event_type": "progress"},
        )
        assert "id" not in result
        assert unknown_id in result["error"]
        assert "not any task, request, memory, or event" in result["error"]

    @pytest.mark.asyncio
    async def test_log_event_accepts_session_bound_dispatch_task(
        self, mcp, auth_user, repo, test_organization,
    ):
        """A dispatched session may log events on the exact task it runs.

        Its request can be daemon-owned (a scheduled pass scoped to this
        user), which user-scoped request visibility hides — the defect that
        rejected three correctly-identified dispatch rows in Oct–Nov 2026.
        """
        from lucent.auth import set_current_api_key_info
        from lucent.llm.context import set_llm_context

        req = await repo.create_request(
            title="Daemon-owned dispatched request",
            org_id=str(test_organization["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Dispatched task",
            org_id=str(test_organization["id"]),
        )
        task_id = str(task["id"])

        # The task is real but invisible under the user-scoped request rule.
        from lucent.tools.requests import _request_visibility_args

        assert (
            await repo.get_task_for_requester(
                task_id,
                str(test_organization["id"]),
                **_request_visibility_args(auth_user["id"], "daemon", "user"),
            )
            is None
        )

        # Simulate the daemon's dispatched session: a daemon-owned
        # ``scoped-user-...`` key acting as the member, with the task stamped
        # into the lineage header.
        set_current_user(
            {
                "id": auth_user["id"],
                "organization_id": auth_user["organization_id"],
                "role": "daemon",
                "display_name": auth_user["display_name"],
                "email": auth_user["email"],
                "memory_scope": "user",
                "memory_scope_user_id": str(auth_user["id"]),
            }
        )
        set_current_api_key_info(
            {"name": f"scoped-user-{str(auth_user['id'])[:8]}-deadbeef"}
        )
        set_llm_context(task_id=task_id)
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": task_id, "event_type": "progress", "detail": "bound"},
        )
        assert "id" in result
        assert result["event_type"] == "progress"

    @pytest.mark.asyncio
    async def test_log_event_uses_session_binding_when_task_id_omitted(
        self, mcp, auth_user, repo, test_organization,
    ):
        """A dispatched session may omit task_id and log against its own task.

        The sub-agent prompt never carried the task id, so requiring one left
        sub-agent timelines dark. The session binding is the fallback: the key
        shape was minted by the controller with this task's id in it.
        """
        from lucent.auth import set_current_api_key_info
        from lucent.llm.context import set_llm_context

        req = await repo.create_request(
            title="Daemon-owned bound event request",
            org_id=str(test_organization["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Dispatched bound event task",
            org_id=str(test_organization["id"]),
        )
        task_id = str(task["id"])

        set_current_user(
            {
                "id": auth_user["id"],
                "organization_id": auth_user["organization_id"],
                "role": "daemon",
                "display_name": auth_user["display_name"],
                "email": auth_user["email"],
                "memory_scope": "user",
                "memory_scope_user_id": str(auth_user["id"]),
            }
        )
        set_current_api_key_info(
            {"name": f"scoped-user-{str(auth_user['id'])[:8]}-deadbeef"}
        )
        set_llm_context(task_id=task_id)

        result = await _call(
            mcp,
            "log_task_event",
            {"event_type": "progress", "detail": "no explicit id"},
        )

        assert "id" in result
        assert result["event_type"] == "progress"
        events = await repo.list_task_events(
            task_id, org_id=str(test_organization["id"])
        )
        progress = [e for e in events["items"] if e["event_type"] == "progress"]
        assert [e["detail"] for e in progress] == ["no explicit id"]

    @pytest.mark.asyncio
    async def test_log_event_errors_clearly_when_no_task_available(
        self, mcp, auth_user,
    ):
        """A caller with no explicit id and no dispatch binding is told why."""
        result = await _call(
            mcp,
            "log_task_event",
            {"event_type": "progress", "detail": "orphaned"},
        )

        assert "id" not in result
        assert "task_id is required" in result["error"]
        assert "not bound to a task" in result["error"]
        assert "dispatch context" in result["error"]

    @pytest.mark.asyncio
    async def test_log_event_explicit_id_wins_over_session_binding(
        self, mcp, auth_user, repo, test_organization,
    ):
        """An explicit id is used even when the session is bound to another task."""
        from lucent.auth import set_current_api_key_info
        from lucent.llm.context import set_llm_context

        bound_req = await repo.create_request(
            title="Bound request", org_id=str(test_organization["id"]),
        )
        bound_task = await repo.create_task(
            request_id=str(bound_req["id"]),
            title="Bound task",
            org_id=str(test_organization["id"]),
        )
        explicit_req = await repo.create_request(
            title="Explicit request",
            org_id=str(test_organization["id"]),
            created_by=str(auth_user["id"]),
        )
        explicit_task = await repo.create_task(
            request_id=str(explicit_req["id"]),
            title="Explicit task",
            org_id=str(test_organization["id"]),
        )
        bound_id = str(bound_task["id"])
        explicit_id = str(explicit_task["id"])

        set_current_user(
            {
                "id": auth_user["id"],
                "organization_id": auth_user["organization_id"],
                "role": "daemon",
                "display_name": auth_user["display_name"],
                "email": auth_user["email"],
                "memory_scope": "user",
                "memory_scope_user_id": str(auth_user["id"]),
            }
        )
        set_current_api_key_info(
            {"name": f"scoped-user-{str(auth_user['id'])[:8]}-deadbeef"}
        )
        set_llm_context(task_id=bound_id)

        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": explicit_id, "event_type": "progress", "detail": "explicit"},
        )

        assert "id" in result
        explicit_events = await repo.list_task_events(
            explicit_id, org_id=str(test_organization["id"])
        )
        bound_events = await repo.list_task_events(
            bound_id, org_id=str(test_organization["id"])
        )
        assert [e["detail"] for e in explicit_events["items"]
                if e["event_type"] == "progress"] == ["explicit"]
        assert [
            e for e in bound_events["items"] if e["event_type"] == "progress"
        ] == []

    @pytest.mark.asyncio
    async def test_log_event_rejects_foreign_task_even_when_session_bound(
        self, mcp, auth_user, repo, test_organization,
    ):
        """A foreign explicit id is rejected and never redirected to the bound task.

        The fallback must not turn a wrong id into a silent write on whatever
        task the session happens to be bound to.
        """
        from lucent.auth import set_current_api_key_info
        from lucent.llm.context import set_llm_context

        bound_req = await repo.create_request(
            title="Bound request", org_id=str(test_organization["id"]),
        )
        bound_task = await repo.create_task(
            request_id=str(bound_req["id"]),
            title="Bound task",
            org_id=str(test_organization["id"]),
        )
        foreign_req = await repo.create_request(
            title="Foreign request", org_id=str(test_organization["id"]),
        )
        foreign_task = await repo.create_task(
            request_id=str(foreign_req["id"]),
            title="Foreign task",
            org_id=str(test_organization["id"]),
        )
        bound_id = str(bound_task["id"])
        foreign_id = str(foreign_task["id"])

        set_current_user(
            {
                "id": auth_user["id"],
                "organization_id": auth_user["organization_id"],
                "role": "daemon",
                "display_name": auth_user["display_name"],
                "email": auth_user["email"],
                "memory_scope": "user",
                "memory_scope_user_id": str(auth_user["id"]),
            }
        )
        set_current_api_key_info(
            {"name": f"scoped-user-{str(auth_user['id'])[:8]}-deadbeef"}
        )
        set_llm_context(task_id=bound_id)

        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": foreign_id, "event_type": "progress", "detail": "spoofed"},
        )

        assert "id" not in result
        assert "a different task's id" in result["error"]
        bound_events = await repo.list_task_events(
            bound_id, org_id=str(test_organization["id"])
        )
        foreign_events = await repo.list_task_events(
            foreign_id, org_id=str(test_organization["id"])
        )
        assert [
            e for e in bound_events["items"] if e["event_type"] == "progress"
        ] == []
        assert [
            e for e in foreign_events["items"] if e["event_type"] == "progress"
        ] == []

    @pytest.mark.asyncio
    async def test_log_event_header_alone_does_not_grant_access(
        self, mcp, auth_user, repo, test_organization,
    ):
        """A non-daemon caller cannot claim a task via the lineage header.

        Accepting the session-bound task must not widen writes: only a
        daemon-owned dispatch key establishes the binding, so a plain user
        key that sets ``X-Lucent-Task-Id`` still cannot log events on a task
        it cannot see.
        """
        from lucent.llm.context import set_llm_context

        req = await repo.create_request(
            title="Not this caller's request",
            org_id=str(test_organization["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Not this caller's task",
            org_id=str(test_organization["id"]),
        )
        task_id = str(task["id"])
        set_llm_context(task_id=task_id)
        result = await _call(
            mcp,
            "log_task_event",
            {"task_id": task_id, "event_type": "progress"},
        )
        assert "id" not in result
        assert task_id in result["error"]
        assert "a different task's id" in result["error"]

    @pytest.mark.asyncio
    async def test_log_event_rejects_non_uuid_task_id_with_cause(self, mcp, auth_user):
        """A model-invented id must produce an actionable ToolError.

        Passing a non-UUID straight to the repository raises a bare
        ``ValueError``; the MCP SDK classifies that as a crash and sanitizes
        the message to the causeless literal ``Error executing tool
        log_task_event``. The caller cannot see which argument was wrong or
        what it sent, so it cannot retry correctly.
        """
        from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

        with pytest.raises(ToolError) as excinfo:
            await _call(
                mcp,
                "log_task_event",
                {"task_id": "7303002a", "event_type": "progress"},
            )

        assert not isinstance(excinfo.value, UnexpectedToolError)
        message = str(excinfo.value)
        assert "task_id" in message
        assert "7303002a" in message
        assert "not a valid UUID" in message
        # The causeless literal is exactly the sanitized crash message.
        assert message != "Error executing tool log_task_event"


# ============================================================================
# link_task_memory
# ============================================================================


class TestLinkTaskMemory:
    @pytest_asyncio.fixture
    async def task_id(self, mcp, auth_user, repo, test_organization):
        req = await repo.create_request(
            title="Link Test Request",
            org_id=str(test_organization["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Link Test Task",
            org_id=str(test_organization["id"]),
        )
        return str(task["id"])

    @pytest.mark.asyncio
    async def test_link_memory(self, mcp, auth_user, task_id, test_memory):
        result = await _call(
            mcp,
            "link_task_memory",
            {
                "task_id": task_id,
                "memory_id": str(test_memory["id"]),
                "relation": "created",
            },
        )
        assert result["status"] == "linked"
        assert result["task_id"] == task_id
        assert result["memory_id"] == str(test_memory["id"])

    @pytest.mark.asyncio
    async def test_link_with_read_relation(self, mcp, auth_user, task_id, test_memory):
        result = await _call(
            mcp,
            "link_task_memory",
            {
                "task_id": task_id,
                "memory_id": str(test_memory["id"]),
                "relation": "read",
            },
        )
        assert result["status"] == "linked"

    @pytest.mark.asyncio
    async def test_link_memory_rejects_cross_org_task(
        self, mcp, other_auth_user, task_id, test_memory
    ):
        set_current_user(
            {
                "id": other_auth_user["id"],
                "organization_id": other_auth_user["organization_id"],
                "role": "member",
                "display_name": other_auth_user["display_name"],
                "email": other_auth_user["email"],
            }
        )
        result = await _call(
            mcp,
            "link_task_memory",
            {
                "task_id": task_id,
                "memory_id": str(test_memory["id"]),
                "relation": "created",
            },
        )
        assert result["error"] == "Task not found"


# ============================================================================
# get_request_details
# ============================================================================


class TestGetRequestDetails:
    @pytest_asyncio.fixture
    async def request_id(self, repo, test_organization, auth_user):
        req = await repo.create_request(
            title="Details Test",
            org_id=str(test_organization["id"]),
            description="Testing details endpoint",
            created_by=str(auth_user["id"]),
        )
        return str(req["id"])

    @pytest.mark.asyncio
    async def test_get_details(self, mcp, auth_user, request_id):
        result = await _call(mcp, "get_request_details", {"request_id": request_id})
        assert result["title"] == "Details Test"

    @pytest.mark.asyncio
    async def test_serializes_short_circuited_task_status(
        self, mcp, repo, auth_user, request_id, db_pool
    ):
        """MCP emits the gate-stop status verbatim rather than null/error."""
        task = await repo.create_task(
            request_id=request_id,
            title="Skipped step",
            org_id=str(auth_user["organization_id"]),
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE id = $1",
                task["id"],
            )

        result = await _call(mcp, "get_request_details", {"request_id": request_id})
        statuses = {t["id"]: t["status"] for t in result["tasks"]}
        assert statuses[str(task["id"])] == "short_circuited"

    # ── payload bound (SSE frame limit) ──────────────────────────────────
    #
    # The MCP client transport aborts any SSE event over its default 1 MiB
    # limit with "SSE stream failed: Server-sent event exceeded the 1048576
    # byte limit". A request's detail payload carries every task's full
    # ``result`` text and serializes each task twice (``tasks`` and the
    # ``task_tree`` built from the same dicts), so a request with a few dozen
    # completed tasks had no deliverable detail response at all.

    @pytest_asyncio.fixture
    async def large_request(self, repo, db_pool, test_organization, auth_user):
        """A request whose unbounded detail payload exceeds one SSE frame.

        Twenty tasks at ~50 KB of result text each — the largest result seen
        in production is ~51 KB — which is the exact shape that produced the
        transport failure.
        """
        req = await repo.create_request(
            title="Large Details Test",
            org_id=str(test_organization["id"]),
            description="Oversized detail payload",
            created_by=str(auth_user["id"]),
        )
        request_id = str(req["id"])
        task_ids = []
        async with db_pool.acquire() as conn:
            for i in range(20):
                task = await repo.create_task(
                    request_id=request_id,
                    title=f"Task {i}",
                    org_id=str(test_organization["id"]),
                    sequence_order=i,
                )
                task_ids.append(str(task["id"]))
                await conn.execute(
                    "UPDATE tasks SET status = 'completed', result = $2 "
                    "WHERE id = $1::uuid",
                    task["id"],
                    f"result-{i}-" + ("x" * 50_000),
                )
        return request_id, task_ids

    @pytest.mark.asyncio
    async def test_unbounded_detail_payload_would_exceed_the_frame(
        self, repo, large_request, auth_user
    ):
        """Sanity: the fixture really does reproduce the transport defect."""
        request_id, _ = large_request
        req = await repo.get_request_with_tasks(
            request_id, str(auth_user["organization_id"])
        )
        req["reviews"] = []
        raw = json.dumps(req, default=requests_module._detail_json_default)
        assert len(raw.encode("utf-8")) > 1_048_576

    @pytest.mark.asyncio
    async def test_detail_stays_under_the_sse_frame_limit(self, mcp, large_request):
        """The bound holds server-side even though the limit is client-side."""
        request_id, task_ids = large_request
        raw = await _raw_call(mcp, "get_request_details", {"request_id": request_id})
        assert len(raw.encode("utf-8")) < 1_048_576
        # Bounded to the budget, not merely to the hard limit.
        assert len(raw.encode("utf-8")) <= 900_000

        body = json.loads(raw)
        # Everything the planner reasons on survives the bound.
        assert body["title"] == "Large Details Test"
        assert body["status"]
        assert len(body["tasks"]) == 20
        assert len(body["task_tree"]) == 20
        assert {t["id"] for t in body["tasks"]} == {
            t["id"] for t in body["task_tree"]
        }
        assert all(t["status"] == "completed" for t in body["tasks"])
        assert body["stats"]["total"] == 20
        assert body["reviews"] == []

    @pytest.mark.asyncio
    async def test_truncated_task_names_how_to_get_full_output(
        self, mcp, large_request
    ):
        request_id, task_ids = large_request
        body = await _call(mcp, "get_request_details", {"request_id": request_id})

        assert body["result_text_bounded"] is True
        assert body["result_bytes_original"] > 1_000_000
        assert body["result_bytes_returned"] < body["result_bytes_original"]
        assert body["result_truncated_task_ids"]
        assert "full_result_task_ids" in body["results_note"]

        task = body["tasks"][0]
        assert task["result_truncated"] is True
        assert task["result_bytes"] == len("result-0-" + ("x" * 50_000))
        assert task["result_chars"] > len(task["result"])
        assert task["id"] in task["result_full_fetch"]
        assert "full_result_task_ids" in task["result_full_fetch"]
        assert "request_id" in task["result_full_fetch"]
        # The task_tree copy is the same dict, so it carries the marker too.
        assert body["task_tree"][0]["result_truncated"] is True

    @pytest.mark.asyncio
    async def test_full_result_opt_in_returns_the_named_task_untruncated(
        self, mcp, large_request
    ):
        request_id, task_ids = large_request
        body = await _call(
            mcp,
            "get_request_details",
            {"request_id": request_id, "full_result_task_ids": [task_ids[0]]},
        )
        named = body["tasks"][0]
        assert "result_truncated" not in named
        assert named["result"] == "result-0-" + ("x" * 50_000)
        # Every other task stays bounded — one call never returns all output.
        assert body["tasks"][1]["result_truncated"] is True
        assert body["result_truncated_task_ids"] == task_ids[1:]

    @pytest.mark.asyncio
    async def test_full_result_opt_in_over_budget_names_the_error(
        self, mcp, large_request
    ):
        request_id, task_ids = large_request
        with pytest.raises(ToolError) as excinfo:
            await _call(
                mcp,
                "get_request_details",
                {"request_id": request_id, "full_result_task_ids": task_ids},
            )
        message = str(excinfo.value)
        assert "full_result_task_ids" in message
        assert "budget" in message
        # The message names offending tasks and their sizes, not a bare
        # transport failure.
        assert any(task_id in message for task_id in task_ids)
        assert "bytes" in message

    @pytest.mark.asyncio
    async def test_unknown_full_result_task_id_is_rejected(
        self, mcp, request_id, auth_user
    ):
        with pytest.raises(ToolError) as excinfo:
            await _call(
                mcp,
                "get_request_details",
                {
                    "request_id": request_id,
                    "full_result_task_ids": ["00000000-0000-0000-0000-000000000001"],
                },
            )
        assert "not tasks of request" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_small_request_shape_is_unchanged(
        self, mcp, repo, db_pool, request_id, auth_user
    ):
        """A normal request is returned intact, with no bound markers."""
        task = await repo.create_task(
            request_id=request_id,
            title="Small task",
            org_id=str(auth_user["organization_id"]),
            sequence_order=0,
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'completed', result = $2 "
                "WHERE id = $1::uuid",
                task["id"],
                "short output",
            )

        body = await _call(mcp, "get_request_details", {"request_id": request_id})
        assert body["tasks"][0]["result"] == "short output"
        assert "result_truncated" not in body["tasks"][0]
        assert "result_text_bounded" not in body
        assert "results_note" not in body
        assert len(body["tasks"]) == 1
        assert len(body["task_tree"]) == 1

    @pytest.mark.asyncio
    async def test_not_found(self, mcp, auth_user):
        result = await _call(
            mcp,
            "get_request_details",
            {"request_id": "00000000-0000-0000-0000-000000000000"},
        )
        assert "error" in result

    @pytest.mark.asyncio
    async def test_no_auth(self, mcp, test_user):
        set_current_user(None)
        result = await _call(
            mcp,
            "get_request_details",
            {"request_id": "00000000-0000-0000-0000-000000000000"},
        )
        assert "error" in result


# ============================================================================
# list_pending_requests
# ============================================================================


class TestListPendingRequests:
    @pytest.mark.asyncio
    async def test_empty_list(self, mcp, auth_user):
        result = await _call(mcp, "list_pending_requests")
        assert isinstance(result, dict)
        assert result["items"] == []

    @pytest.mark.asyncio
    async def test_returns_pending(self, mcp, auth_user, repo, test_organization):
        await repo.create_request(
            title="Pending One",
            org_id=str(test_organization["id"]),
            created_by=str(auth_user["id"]),
        )
        result = await _call(mcp, "list_pending_requests")
        assert isinstance(result, dict)
        titles = [r["title"] for r in result["items"]]
        assert "Pending One" in titles

    @pytest.mark.asyncio
    async def test_hides_other_users_activity(
        self, mcp, auth_user, repo, db_pool, clean_test_data
    ):
        users = UserRepository(db_pool)
        other_user = await users.create(
            external_id=f"{clean_test_data}request-tool-peer",
            provider="local",
            organization_id=auth_user["organization_id"],
            email=f"{clean_test_data}request-tool-peer@test.com",
            display_name="Request Tool Peer",
        )
        own_request = await repo.create_request(
            title="Own pending request",
            org_id=str(auth_user["organization_id"]),
            created_by=str(auth_user["id"]),
        )
        other_request = await repo.create_request(
            title="Other pending request",
            org_id=str(auth_user["organization_id"]),
            created_by=str(other_user["id"]),
        )
        own_task = await repo.create_task(
            request_id=str(own_request["id"]),
            title="Own pending task",
            org_id=str(auth_user["organization_id"]),
        )
        other_task = await repo.create_task(
            request_id=str(other_request["id"]),
            title="Other pending task",
            org_id=str(auth_user["organization_id"]),
        )

        pending = await _call(mcp, "list_pending_requests")
        assert {item["id"] for item in pending["items"]} == {str(own_request["id"])}

        active = await _call(mcp, "list_active_work")
        assert {item["id"] for item in active["items"]} == {str(own_request["id"])}

        tasks = await _call(mcp, "list_pending_tasks")
        assert {item["id"] for item in tasks["items"]} == {str(own_task["id"])}
        assert str(other_task["id"]) not in {item["id"] for item in tasks["items"]}

    @pytest.mark.asyncio
    async def test_no_auth(self, mcp, test_user):
        set_current_user(None)
        result = await _call(mcp, "list_pending_requests")
        assert "error" in result


# ============================================================================
# Request and task mutations
# ============================================================================


class TestRequestTaskMutations:
    @pytest.mark.asyncio
    async def test_updates_and_cancels_owned_work(self, mcp, auth_user, repo):
        request = await repo.create_request(
            title="Mutable request",
            org_id=str(auth_user["organization_id"]),
            created_by=str(auth_user["id"]),
        )
        task = await repo.create_task(
            request_id=str(request["id"]),
            title="Original task title",
            org_id=str(auth_user["organization_id"]),
        )

        updated_task = await _call(
            mcp,
            "update_task",
            {"task_id": str(task["id"]), "title": "Updated task title"},
        )
        assert updated_task["title"] == "Updated task title"

        cancelled_task = await _call(mcp, "cancel_task", {"task_id": str(task["id"])})
        assert cancelled_task["status"] == "cancelled"

        cancelled_request = await _call(
            mcp,
            "update_request_status",
            {"request_id": str(request["id"]), "status": "cancelled"},
        )
        assert cancelled_request["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_cannot_mutate_peer_work(self, mcp, auth_user, repo, db_pool, clean_test_data):
        peer = await UserRepository(db_pool).create(
            external_id=f"{clean_test_data}mutation-peer",
            provider="local",
            organization_id=auth_user["organization_id"],
            email=f"{clean_test_data}mutation-peer@test.com",
            display_name="Mutation Peer",
        )
        request = await repo.create_request(
            title="Peer request",
            org_id=str(auth_user["organization_id"]),
            created_by=str(peer["id"]),
        )
        task = await repo.create_task(
            request_id=str(request["id"]),
            title="Peer task",
            org_id=str(auth_user["organization_id"]),
        )

        task_result = await _call(
            mcp,
            "update_task",
            {"task_id": str(task["id"]), "title": "Attempted peer edit"},
        )
        assert "error" in task_result
        request_result = await _call(
            mcp,
            "update_request_status",
            {"request_id": str(request["id"]), "status": "cancelled"},
        )
        assert "error" in request_result

        assert (await repo.get_task(str(task["id"]), str(auth_user["organization_id"])))[
            "title"
        ] == "Peer task"
        assert (await repo.get_request(str(request["id"]), str(auth_user["organization_id"])))[
            "status"
        ] == "pending"

    def test_user_scoped_daemon_key_cannot_mutate_a_peer_request(self):
        """Role 'daemon' on the key's owning account is not a mutation bypass.

        A ``memory_scope='user'`` key is owned by the daemon-service account
        (role 'daemon') but acts as the scoped user. The org-wide arm of the
        mutation gate must therefore key on the effective user and the scope,
        not on the account role.
        """
        from lucent.tools.requests import _can_mutate_request

        peer_id = uuid4()
        scoped_user_id = uuid4()
        peer_request = {"created_by": str(peer_id)}

        assert (
            _can_mutate_request(
                peer_request,
                scoped_user_id,
                "daemon",
                memory_scope="user",
            )
            is False
        )
        # The owner arm still applies to the effective scoped user.
        assert (
            _can_mutate_request(
                {"created_by": str(scoped_user_id)},
                scoped_user_id,
                "daemon",
                memory_scope="user",
            )
            is True
        )
        # A genuine daemon-wide key keeps its cross-user authority.
        assert (
            _can_mutate_request(peer_request, scoped_user_id, "daemon", memory_scope=None)
            is True
        )


# ============================================================================
# list_available_models
# ============================================================================


@pytest.mark.usefixtures("available_model")
class TestListAvailableModels:
    @pytest.mark.asyncio
    async def test_returns_models(self, mcp, auth_user):
        result = await _call(mcp, "list_available_models")
        assert "models" in result
        assert "default_model" in result
        assert "guidance" in result
        assert isinstance(result["models"], list)
        assert len(result["models"]) > 0

    @pytest.mark.asyncio
    async def test_model_fields(self, mcp, auth_user):
        result = await _call(mcp, "list_available_models")
        m = result["models"][0]
        for field in ("id", "name", "provider", "category", "supports_tools", "notes", "tags"):
            assert field in m

    @pytest.mark.asyncio
    async def test_category_filter(self, mcp, auth_user):
        result = await _call(mcp, "list_available_models", {"category": "fast"})
        assert all(m["category"] == "fast" for m in result["models"])

    @pytest.mark.asyncio
    async def test_unknown_category_returns_empty(self, mcp, auth_user):
        result = await _call(mcp, "list_available_models", {"category": "nonexistent"})
        assert result["models"] == []
        assert result["default_model"] is None

    @pytest.mark.asyncio
    async def test_recommended_included_when_agent_type_given(self, mcp, auth_user):
        result = await _call(mcp, "list_available_models", {"agent_type": "code"})
        assert "recommended" in result
        assert "recommendation" in result
        assert isinstance(result["recommended"], str)
        assert len(result["recommended"]) > 0
        assert result["recommendation"]["model"] == result["recommended"]
        assert "reason" in result["recommendation"]

    @pytest.mark.asyncio
    async def test_no_recommended_without_agent_type(self, mcp, auth_user):
        result = await _call(mcp, "list_available_models")
        assert "recommended" not in result

    @pytest.mark.asyncio
    async def test_user_scoped_context_uses_effective_users_role(
        self, mcp, db_pool, test_user, clean_test_data, monkeypatch
    ):
        from lucent.db.models import ModelRepository
        from lucent.model_registry import ModelInfo

        owner = await UserRepository(db_pool).create(
            external_id=f"{clean_test_data}model_owner",
            provider="local",
            organization_id=test_user["organization_id"],
            email=f"{clean_test_data}model_owner@test.com",
        )
        model_id = f"{clean_test_data}private-model"
        await ModelRepository(db_pool).create_model(
            model_id,
            "test",
            "Private Model",
            org_id=str(test_user["organization_id"]),
            owner_user_id=str(owner["id"]),
        )
        try:
            model = ModelInfo(
                id=model_id,
                provider="test",
                name="Private Model",
                category="general",
            )
            monkeypatch.setattr(
                "lucent.model_registry.get_model",
                lambda candidate: model if candidate == model_id else None,
            )
            set_current_user(
                {
                    "id": owner["id"],
                    "organization_id": test_user["organization_id"],
                    "role": "admin",
                    "memory_scope": "user",
                    "memory_scope_user_id": test_user["id"],
                }
            )

            result = await _call(mcp, "list_available_models")

            assert model_id not in {item["id"] for item in result["models"]}
        finally:
            set_current_user(None)
            async with db_pool.acquire() as conn:
                await conn.execute("DELETE FROM models WHERE id = $1", model_id)


# ============================================================================
# list_pending_tasks
# ============================================================================


class TestListPendingTasks:
    @pytest.mark.asyncio
    async def test_empty_list(self, mcp, auth_user):
        result = await _call(mcp, "list_pending_tasks")
        assert isinstance(result, dict)
        assert result["items"] == []

    @pytest.mark.asyncio
    async def test_returns_tasks(self, mcp, auth_user, repo, test_organization):
        req = await repo.create_request(
            title="Task List Test",
            org_id=str(test_organization["id"]),
            created_by=str(auth_user["id"]),
        )
        await repo.create_task(
            request_id=str(req["id"]),
            title="Queued Task",
            org_id=str(test_organization["id"]),
        )
        result = await _call(mcp, "list_pending_tasks")
        assert isinstance(result, dict)
        titles = [t["title"] for t in result["items"]]
        assert "Queued Task" in titles

    @pytest.mark.asyncio
    async def test_no_auth(self, mcp, test_user):
        set_current_user(None)
        result = await _call(mcp, "list_pending_tasks")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_omits_gate_stop_tasks(
        self, mcp, auth_user, repo, test_organization
    ):
        """A gate-stop task is settled work, never dispatchable."""
        org_id = str(test_organization["id"])
        req = await repo.create_request(
            title="Gate Stop List Test",
            org_id=org_id,
            created_by=str(auth_user["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Settled by gate",
            org_id=org_id,
            sequence_order=0,
        )
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE id = $1",
                task["id"],
            )

        result = await _call(mcp, "list_pending_tasks")

        assert "Settled by gate" not in [t["title"] for t in result["items"]]


class TestListQueuedTasks:
    @pytest.mark.asyncio
    async def test_returns_sequence_blocked_task(self, mcp, auth_user, repo, test_organization):
        req = await repo.create_request(
            title="Queued List Test",
            org_id=str(test_organization["id"]),
            created_by=str(auth_user["id"]),
        )
        await repo.create_task(
            request_id=str(req["id"]),
            title="Ready stage",
            org_id=str(test_organization["id"]),
            sequence_order=0,
        )
        await repo.create_task(
            request_id=str(req["id"]),
            title="Blocked stage",
            org_id=str(test_organization["id"]),
            sequence_order=1,
        )

        result = await _call(mcp, "list_queued_tasks")

        titles = {task["title"] for task in result["items"]}
        assert {"Ready stage", "Blocked stage"} <= titles

    @pytest.mark.asyncio
    async def test_omits_gate_stop_tasks(
        self, mcp, auth_user, repo, test_organization
    ):
        """The queued backlog is pending/planned only: a gate stop is not queued."""
        org_id = str(test_organization["id"])
        req = await repo.create_request(
            title="Gate Stop Queue Test",
            org_id=org_id,
            created_by=str(auth_user["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Settled by gate",
            org_id=org_id,
            sequence_order=0,
        )
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE id = $1",
                task["id"],
            )

        result = await _call(mcp, "list_queued_tasks")

        assert "Settled by gate" not in [t["title"] for t in result["items"]]


# ============================================================================
# create_task decision steps
# ============================================================================


class TestCreateTaskFlowGate:
    """A gate specification must be authorable through every MCP task surface.

    Both the standalone ``create_task`` tool and a bulk ``create_request``
    task_plan reach the repository, so both must store the spec unchanged and
    refuse a malformed one with the same message.
    """

    _UPSERT_AGENT_DEFINITION_SQL = (
        "INSERT INTO agent_definitions "
        "(name, organization_id, content, status, owner_user_id) "
        "VALUES ($1, $2, $3, 'active', $4) "
        "ON CONFLICT (name, organization_id) DO UPDATE SET "
        "status = 'active', owner_user_id = EXCLUDED.owner_user_id"
    )

    async def _ensure_code_agent(self, db_pool, user):
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                user["organization_id"],
                "test definition",
                user["id"],
            )

    @pytest_asyncio.fixture
    async def gated_request_id(self, mcp, auth_user):
        result = await _call(mcp, "create_request", {"title": "Gate parent"})
        return result["id"]

    @pytest.mark.asyncio
    async def test_create_task_round_trips_gate_spec(
        self, mcp, auth_user, repo, db_pool, gated_request_id
    ):
        await self._ensure_code_agent(db_pool, auth_user)

        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": gated_request_id,
                "title": "Gated task",
                "agent_type": "code",
                "output_contract": _GATE_CONTRACT,
            },
        )

        assert "error" not in result, result
        task = await repo.get_task(result["id"], str(auth_user["organization_id"]))
        assert _stored_contract(task) == _GATE_CONTRACT

    @pytest.mark.asyncio
    async def test_create_task_rejects_malformed_gate(
        self, mcp, auth_user, db_pool, gated_request_id
    ):
        await self._ensure_code_agent(db_pool, auth_user)
        malformed = {
            **_GATE_CONTRACT,
            "gate": {"path": "should_act", "stop_value": "no"},
        }

        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": gated_request_id,
                "title": "Bad gate",
                "agent_type": "code",
                "output_contract": malformed,
            },
        )

        assert "error" in result
        assert "output_contract.gate.stop_value must be a boolean" in result["error"]

    @pytest.mark.asyncio
    async def test_create_request_task_plan_round_trips_gate_spec(
        self, mcp, auth_user, repo, db_pool
    ):
        await self._ensure_code_agent(db_pool, auth_user)

        result = await _call(
            mcp,
            "create_request",
            {
                "title": "Gated plan",
                "decomposition_mode": "author",
                "task_plan": [
                    {
                        "title": "Gated plan task",
                        "agent_type": "code",
                        "output_contract": _GATE_CONTRACT,
                    }
                ],
            },
        )

        assert "error" not in result, result
        tasks = await repo.list_tasks(
            result["id"], org_id=str(auth_user["organization_id"])
        )
        assert len(tasks["items"]) == 1
        assert _stored_contract(tasks["items"][0]) == _GATE_CONTRACT == _GATE_CONTRACT

    @pytest.mark.asyncio
    async def test_create_request_task_plan_rejects_malformed_gate(
        self, mcp, auth_user, db_pool
    ):
        await self._ensure_code_agent(db_pool, auth_user)
        malformed = {
            **_GATE_CONTRACT,
            "gate": {"path": "", "stop_value": False},
        }

        result = await _call(
            mcp,
            "create_request",
            {
                "title": "Bad gated plan",
                "decomposition_mode": "author",
                "task_plan": [
                    {
                        "title": "Bad gate",
                        "agent_type": "code",
                        "output_contract": malformed,
                    }
                ],
            },
        )

        assert "error" in result
        assert "output_contract.gate.path must be a non-empty string" in result["error"]


class TestCreateTaskDecision:
    """Decision-step payloads on create_task (agent_type 'decision-step')."""

    def _decision_model_registry(self, monkeypatch, model_id: str):
        """Expose a decision-class ModelInfo like a DB-loaded registry would."""
        from lucent import model_registry
        from lucent.model_registry import ModelInfo

        model = ModelInfo(
            id=model_id,
            provider="ollama",
            name="Nimble",
            category="decision",
            model_class="decision",
            supports_tools=False,
            engine="langchain",
            enabled=True,
        )
        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.setattr(
            model_registry, "_MODEL_BY_ID", {model.id: model}
        )
        return model

    async def _seed_decision_model(self, db_pool, org_id, model_id):
        """Org-shared decision row (owner NULL → accessible members probe)."""
        from lucent.db.models import ModelRepository

        return await ModelRepository(db_pool).create_model(
            model_id=model_id,
            provider="ollama",
            name="Test decision model",
            category="decision",
            model_class="decision",
            engine="langchain",
            org_id=str(org_id),
        )

    async def _grant_org_read(self, db_pool, org_id, model_id, user_id):
        """File the org-read clearance that drives the authorized pool."""
        from uuid import UUID

        await db_pool.execute(
            """
            INSERT INTO auth_clearances
                (auth_id, role, principal_type, principal_id, granted_by)
            SELECT m.auth_id, 'read', 'org', m.organization_id, $3
            FROM models m WHERE m.id = $1 AND m.organization_id = $2
            ON CONFLICT DO NOTHING
            """,
            model_id,
            UUID(str(org_id)),
            UUID(str(user_id)),
        )

    def _upsert_decision_agent_sql(self):
        return (
            "INSERT INTO agent_definitions "
            "(name, organization_id, content, status, owner_user_id) "
            "VALUES ('decision-step', $1, 'test decision definition', "
            "'active', $2) "
            "ON CONFLICT (name, organization_id) DO UPDATE SET "
            "status = 'active', owner_user_id = EXCLUDED.owner_user_id"
        )

    @pytest.mark.asyncio
    async def test_create_decision_task(self, mcp, auth_user, db_pool, monkeypatch):
        request = await _call(mcp, "create_request", {"title": "Decision parent"})
        model_id = f"decision-{uuid4()}"
        self._decision_model_registry(monkeypatch, model_id)
        await self._seed_decision_model(db_pool, auth_user["organization_id"], model_id)
        await self._grant_org_read(
            db_pool, auth_user["organization_id"], model_id, auth_user["id"]
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._upsert_decision_agent_sql(),
                auth_user["organization_id"],
                auth_user["id"],
            )
        try:
            result = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request["id"],
                    "title": "Decision step",
                    "agent_type": "decision-step",
                    "decision_config": {
                        "questions": [
                            {
                                "name": "fulfilled",
                                "type": "noul",
                                "instructions": "Was it fulfilled?",
                            }
                        ],
                        "model": model_id,
                    },
                },
            )
        finally:
            from lucent.db.models import ModelRepository

            await ModelRepository(db_pool).delete_model(model_id)
        assert "id" in result, result
        assert result["agent_type"] == "decision-step"

    @pytest.mark.asyncio
    async def test_decision_config_pairing_errors(self, mcp, auth_user):
        request = await _call(mcp, "create_request", {"title": "Decision pairing"})
        config = {
            "questions": [
                {"name": "q", "type": "noul", "instructions": "check"}
            ]
        }

        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request["id"],
                "title": "Wrong pairing",
                "agent_type": "code",
                "decision_config": config,
            },
        )
        assert "decision-step" in result["error"]

        result = await _call(
            mcp,
            "create_task",
            {"request_id": request["id"], "title": "No config",
             "agent_type": "decision-step"},
        )
        assert "requires decision_config" in result["error"]

        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request["id"],
                "title": "Both contracts",
                "agent_type": "decision-step",
                "decision_config": config,
                "output_contract": {"json_schema": {"type": "object"}},
            },
        )
        assert "cannot be combined" in result["error"]

        choice_config = {
            "questions": [
                {
                    "name": "route",
                    "type": "choice",
                    "instructions": "pick",
                    "criteria": {"a": "", "b": ""},
                }
            ],
            "threshold_policy": {"questions": {"route": 0.5}},
        }
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request["id"],
                "title": "Choice threshold",
                "agent_type": "decision-step",
                "decision_config": choice_config,
            },
        )
        assert "cannot carry a threshold" in result["error"]

    @pytest.mark.asyncio
    async def test_decision_step_needs_available_model(
        self, mcp, auth_user, db_pool, monkeypatch
    ):
        request = await _call(mcp, "create_request", {"title": "Decision probe"})
        config = {
            "questions": [
                {"name": "q", "type": "noul", "instructions": "check"}
            ]
        }

        import lucent.db.models as db_models

        async def _empty_probe(*_args, **_kwargs):
            return []

        monkeypatch.setattr(
            db_models, "decision_models_available_for_user", _empty_probe
        )
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request["id"],
                "title": "No decision model",
                "agent_type": "decision-step",
                "decision_config": config,
            },
        )
        assert "No enabled decision-class model" in result["error"]


class TestCreateTaskFusion:
    """Fusion payloads on create_task (chat candidates + decision arbiter)."""

    def _fusion_config(self, **overrides):
        config = {
            "mode": "best_of_n",
            "candidates": {"count": 2},
            "arbiter": {
                "questions": [
                    {"name": "fulfilled", "type": "noul", "instructions": "done?"}
                ]
            },
        }
        config.update(overrides)
        return config

    async def _seed_chat_agent(self, db_pool, org_id, user_id, name: str = "code"):
        async with db_pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO agent_definitions "
                "(name, organization_id, content, status, owner_user_id) "
                "VALUES ($1, $2, 'test chat agent definition', 'active', $3) "
                "ON CONFLICT (name, organization_id) DO UPDATE SET "
                "status = 'active', owner_user_id = EXCLUDED.owner_user_id",
                name,
                org_id,
                user_id,
            )

    async def _enable_best_of_n(self, db_pool, org_id, user_id):
        from lucent.db.runtime_settings import RuntimeSettingsRepository
        from lucent.settings import set_runtime_setting_cache

        await RuntimeSettingsRepository(db_pool).upsert_setting(
            organization_id=str(org_id),
            key="fusion.best_of_n_enabled",
            value=True,
            value_type="boolean",
            user_id=str(user_id),
        )
        set_runtime_setting_cache(org_id, "fusion.best_of_n_enabled", True)

    async def _disable_best_of_n(self, db_pool, org_id):
        from lucent.db.runtime_settings import RuntimeSettingsRepository
        from lucent.settings import clear_runtime_setting_cache

        await RuntimeSettingsRepository(db_pool).delete_setting(
            str(org_id), "fusion.best_of_n_enabled"
        )
        clear_runtime_setting_cache(org_id, "fusion.best_of_n_enabled")

    @pytest.mark.asyncio
    async def test_create_fusion_task_when_enabled(
        self, mcp, auth_user, db_pool
    ):
        request = await _call(mcp, "create_request", {"title": "Fusion parent"})
        await self._seed_chat_agent(db_pool, auth_user["organization_id"], auth_user["id"])
        await self._enable_best_of_n(
            db_pool, auth_user["organization_id"], auth_user["id"]
        )
        try:
            result = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request["id"],
                    "title": "Fusion fan-out",
                    "fusion_config": self._fusion_config(),
                },
            )
        finally:
            await self._disable_best_of_n(db_pool, auth_user["organization_id"])
        assert "id" in result, result

    @pytest.mark.asyncio
    async def test_create_fusion_task_flag_off(self, mcp, auth_user):
        request = await _call(mcp, "create_request", {"title": "Fusion gate"})
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request["id"],
                "title": "Fusion fan-out",
                "fusion_config": self._fusion_config(),
            },
        )
        assert "not enabled" in result["error"]

    @pytest.mark.asyncio
    async def test_create_fusion_task_pairing_errors(self, mcp, auth_user, db_pool):
        request = await _call(mcp, "create_request", {"title": "Fusion pairing"})
        await self._seed_chat_agent(db_pool, auth_user["organization_id"], auth_user["id"])
        await self._enable_best_of_n(
            db_pool, auth_user["organization_id"], auth_user["id"]
        )
        try:
            fused_together = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request["id"],
                    "title": "Both kinds",
                    "agent_type": "code",
                    "decision_config": {
                        "questions": [
                            {
                                "name": "q",
                                "type": "noul",
                                "instructions": "check",
                            }
                        ]
                    },
                    "fusion_config": self._fusion_config(),
                },
            )
            decision_agent = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request["id"],
                    "title": "Decision agent",
                    "agent_type": "decision-step",
                    "fusion_config": self._fusion_config(),
                },
            )
            malformed = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request["id"],
                    "title": "No arbiter",
                    "fusion_config": {"mode": "best_of_n"},
                },
            )
        finally:
            await self._disable_best_of_n(db_pool, auth_user["organization_id"])
        # The decision block fires before the fusion block when a payload
        # carries decision_config or names a decision-step agent.
        assert "not both" in fused_together["error"] or "decision-step" in fused_together["error"]
        assert (
            "chat agent" in decision_agent["error"]
            or "requires decision_config" in decision_agent["error"]
        )
        assert (
            "arbiter" in malformed["error"] or "candidates" in malformed["error"]
        )


# ============================================================================
# Remote targeting (Agent Control Protocol)
# ============================================================================


class TestRemoteTargeting:
    """Agents must be able to discover remotes and pin work to them."""

    _UPSERT_AGENT_DEFINITION_SQL = TestCreateTask._UPSERT_AGENT_DEFINITION_SQL

    @pytest_asyncio.fixture
    async def request_id(self, mcp, auth_user):
        result = await _call(mcp, "create_request", {"title": "Remote Parent"})
        return result["id"]

    @pytest_asyncio.fixture
    async def agent_def(self, db_pool, auth_user):
        async with db_pool.acquire() as conn:
            await conn.execute(
                self._UPSERT_AGENT_DEFINITION_SQL,
                "code",
                auth_user["organization_id"],
                "test definition",
                auth_user["id"],
            )

    @pytest_asyncio.fixture
    async def remote(self, db_pool, auth_user):
        from lucent.db.remotes import RemoteRepository

        row, token = await RemoteRepository(db_pool).create(
            org_id=str(auth_user["organization_id"]),
            name=f"test-remote-{str(uuid4())[:8]}",
            created_by=str(auth_user["id"]),
            description="Unit-test remote",
        )
        yield row
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM remote_instances WHERE organization_id = $1",
                auth_user["organization_id"],
            )
            await conn.execute(
                "DELETE FROM api_keys WHERE user_id IN "
                "(SELECT id FROM users WHERE organization_id = $1 "
                "AND external_id LIKE 'remote-agent:%')",
                auth_user["organization_id"],
            )
            await conn.execute(
                "DELETE FROM users WHERE organization_id = $1 "
                "AND external_id LIKE 'remote-agent:%'",
                auth_user["organization_id"],
            )

    @pytest.mark.asyncio
    async def test_list_remotes_exposes_targetable_id(self, mcp, auth_user, remote):
        result = await _call(mcp, "list_remotes", {})
        assert result["active_count"] == 1
        entry = next(r for r in result["remotes"] if r["id"] == str(remote["id"]))
        assert entry["name"] == remote["name"]
        assert entry["status"] == "active"
        assert entry["targetable"] is True
        # Freshly created remotes have never polled.
        assert entry["never_seen"] is True
        assert result["remote_targeting"]

    @pytest.mark.asyncio
    async def test_list_remotes_empty_org_is_actionable(self, mcp, auth_user):
        result = await _call(mcp, "list_remotes", {})
        assert result["remotes"] == []
        assert result["active_count"] == 0
        assert "No remotes are registered" in result["remote_targeting"]

    @pytest.mark.asyncio
    async def test_list_remotes_marks_disabled_untargetable(
        self, mcp, auth_user, remote, db_pool
    ):
        from lucent.db.remotes import RemoteRepository

        await RemoteRepository(db_pool).update(
            str(remote["id"]), str(auth_user["organization_id"]), status="disabled"
        )
        result = await _call(mcp, "list_remotes", {})
        entry = next(r for r in result["remotes"] if r["id"] == str(remote["id"]))
        assert entry["status"] == "disabled"
        assert entry["targetable"] is False
        assert result["active_count"] == 0

    @pytest.mark.asyncio
    async def test_create_task_pins_remote(
        self, mcp, auth_user, request_id, remote, agent_def
    ):
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Run on the remote",
                "agent_type": "code",
                "remote_target_id": str(remote["id"]),
            },
        )
        assert "error" not in result, result
        assert result["remote_target_id"] == str(remote["id"])
        assert result["remote_name"] == remote["name"]

    @pytest.mark.asyncio
    async def test_unknown_remote_id_is_rejected_with_discovery_hint(
        self, mcp, auth_user, request_id, remote, agent_def
    ):
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Bad remote",
                "agent_type": "code",
                "remote_target_id": str(uuid4()),
            },
        )
        assert "error" in result
        assert "list_remotes" in result["error"]

    @pytest.mark.asyncio
    async def test_disabled_remote_cannot_be_targeted(
        self, mcp, auth_user, request_id, remote, agent_def, db_pool
    ):
        from lucent.db.remotes import RemoteRepository

        await RemoteRepository(db_pool).update(
            str(remote["id"]), str(auth_user["organization_id"]), status="disabled"
        )
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Disabled remote",
                "agent_type": "code",
                "remote_target_id": str(remote["id"]),
            },
        )
        assert "error" in result
        assert "active remote" in result["error"]

    @pytest.mark.asyncio
    async def test_remote_and_sandbox_are_mutually_exclusive(
        self, mcp, auth_user, request_id, remote, agent_def, capable_organization
    ):
        result = await _call(
            mcp,
            "create_task",
            {
                "request_id": request_id,
                "title": "Both placements",
                "agent_type": "code",
                "remote_target_id": str(remote["id"]),
                "sandbox_template_id": str(uuid4()),
            },
        )
        assert "error" in result
        assert "cannot be combined" in result["error"]

    @pytest.mark.asyncio
    async def test_decision_task_cannot_target_remote(
        self, mcp, auth_user, request_id, remote, db_pool, monkeypatch
    ):
        """Decision/fusion tasks execute in-process; a remote pin is nonsense."""
        model_id = f"decision-{uuid4()}"
        TestCreateTaskDecision()._decision_model_registry(monkeypatch, model_id)
        await TestCreateTaskDecision()._seed_decision_model(
            db_pool, auth_user["organization_id"], model_id
        )
        await TestCreateTaskDecision()._grant_org_read(
            db_pool, auth_user["organization_id"], model_id, auth_user["id"]
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                TestCreateTaskDecision()._upsert_decision_agent_sql(),
                auth_user["organization_id"],
                auth_user["id"],
            )
        try:
            result = await _call(
                mcp,
                "create_task",
                {
                    "request_id": request_id,
                    "title": "Decision on a remote",
                    "agent_type": "decision-step",
                    "decision_config": {
                        "questions": [
                            {
                                "name": "q",
                                "type": "noul",
                                "instructions": "check",
                            }
                        ],
                        "model": model_id,
                    },
                    "remote_target_id": str(remote["id"]),
                },
            )
        finally:
            from lucent.db.models import ModelRepository

            await ModelRepository(db_pool).delete_model(model_id)
        assert "error" in result
        assert "agent tasks only" in result["error"]

    @pytest.mark.asyncio
    async def test_task_plan_entry_can_target_remote(
        self, mcp, auth_user, remote, agent_def
    ):
        result = await _call(
            mcp,
            "create_request",
            {
                "title": "Plan with a remote task",
                "task_plan": [
                    {
                        "title": "Collect host facts",
                        "description": "Report this machine's uname and disk usage.",
                        "agent_type": "code",
                        "sequence_order": 0,
                        "remote_target_id": str(remote["id"]),
                    }
                ],
            },
        )
        assert "error" not in result, result
        assert result["tasks_created"] == 1

    @pytest.mark.asyncio
    async def test_create_request_from_chat_explains_reporting(
        self, mcp, auth_user, db_pool
    ):
        """A chat-authored request must say its results come back to the chat.

        The daemon owns execution but the conversation stays the supervisor:
        report cards land in the transcript and a reply turn is generated. A
        caller that is not told this will poll the Requests UI — or tell the
        person it has no way to know what happened to work it started itself.
        """
        from lucent.db.llm_sessions import LLMSessionRepository
        from lucent.llm.context import clear_llm_context, set_llm_context

        repo = LLMSessionRepository(db_pool)
        session = await repo.create_session(
            kind="chat",
            org_id=str(auth_user["organization_id"]),
            user_id=str(auth_user["id"]),
            model="test-model",
        )
        set_llm_context(session_id=str(session["id"]))
        try:
            result = await _call(
                mcp,
                "create_request",
                {"title": "Work delegated from a chat", "description": "Do the thing."},
            )
        finally:
            clear_llm_context()

        assert "error" not in result, result
        reporting = result.get("reporting")
        assert reporting, result
        assert reporting["to"] == "this conversation"
        # The model must be told the result arrives on its own, and that it
        # already has a digest — the two behaviours that were missing.
        assert "report card" in reporting["how"]
        assert "DELEGATED WORK" in reporting["answer_from"]
        assert "Do not wait" in reporting["next_turn_note"]

    @pytest.mark.asyncio
    async def test_create_request_outside_chat_has_no_reporting_block(
        self, mcp, auth_user
    ):
        """No chat session means nowhere to report back to — stay silent."""
        result = await _call(
            mcp,
            "create_request",
            {"title": "Daemon-authored work", "description": "Planner territory."},
        )
        assert "error" not in result, result
        assert "reporting" not in result

    @pytest.mark.asyncio
    async def test_task_plan_entry_rejects_bad_remote(
        self, mcp, auth_user, remote, agent_def
    ):
        result = await _call(
            mcp,
            "create_request",
            {
                "title": "Plan with a bogus remote",
                "task_plan": [
                    {
                        "title": "Bad pin",
                        "agent_type": "code",
                        "remote_target_id": str(uuid4()),
                    }
                ],
            },
        )
        assert "error" in result
        assert "task_plan[0]" in result["error"]
        assert "list_remotes" in result["error"]

    @pytest.mark.asyncio
    async def test_task_plan_entry_rejects_remote_with_sandbox(
        self, mcp, auth_user, remote, agent_def, capable_organization
    ):
        result = await _call(
            mcp,
            "create_request",
            {
                "title": "Plan with conflicting placements",
                "task_plan": [
                    {
                        "title": "Conflict",
                        "agent_type": "code",
                        "remote_target_id": str(remote["id"]),
                        "sandbox_template_id": str(uuid4()),
                    }
                ],
            },
        )
        assert "error" in result
        assert "cannot be combined" in result["error"]

    @pytest.mark.asyncio
    async def test_list_remotes_reports_executor_contract(
        self, mcp, auth_user, remote, db_pool
    ):
        """Task authors need the command contract, not just an id."""
        from lucent.db.remotes import RemoteRepository

        await RemoteRepository(db_pool).record_reported_capabilities(
            str(remote["id"]),
            str(auth_user["organization_id"]),
            {"executor": "shell", "shell": "/bin/zsh", "hostname": "builder"},
        )
        result = await _call(mcp, "list_remotes", {})
        entry = next(r for r in result["remotes"] if r["id"] == str(remote["id"]))
        assert entry["executor"] == "shell"
        assert "fenced code block" in entry["description_contract"]
        assert entry["capabilities"]["shell"] == "/bin/zsh"

    def test_description_contract_varies_by_executor(self):
        from lucent.tools.requests import _remote_description_contract

        assert "fenced code block" in _remote_description_contract(
            {"executor": "shell"}
        )
        assert "stdin" in _remote_description_contract(
            {"executor": "command", "command": ["python3", "run.py"]}
        )
        assert "echoes" in _remote_description_contract({"executor": "noop"})
        assert "not reported" in _remote_description_contract({})
        # A JSONB string (as asyncpg may hand it back) must decode too.
        assert "fenced code block" in _remote_description_contract(
            '{"executor": "shell"}'
        )

    @pytest.mark.asyncio
    async def test_heartbeat_records_reported_capabilities(self, db_pool, auth_user):
        """The remote is the authority on how it executes work."""
        from lucent.db.remotes import RemoteRepository

        repo = RemoteRepository(db_pool)
        row, token = await repo.create(
            org_id=str(auth_user["organization_id"]),
            name=f"hb-remote-{str(uuid4())[:8]}",
            created_by=str(auth_user["id"]),
        )
        try:
            await repo.record_reported_capabilities(
                str(row["id"]),
                str(auth_user["organization_id"]),
                {
                    "executor": "shell",
                    "shell": "/bin/zsh",
                    "hostname": "mac",
                    "pid": 42,
                    # Not on the allowlist; must never be persisted.
                    "evil": "payload",
                },
            )
            stored = await repo.get(str(row["id"]), str(auth_user["organization_id"]))
            # asyncpg returns JSONB as a JSON string in this deployment.
            caps = stored["capabilities"]
            if isinstance(caps, str):
                caps = json.loads(caps)
            assert caps["executor"] == "shell"
            assert caps["shell"] == "/bin/zsh"
            assert caps["hostname"] == "mac"
            assert "evil" not in caps
        finally:
            async with db_pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM remote_instances WHERE organization_id = $1",
                    auth_user["organization_id"],
                )
                await conn.execute(
                    "DELETE FROM api_keys WHERE user_id IN "
                    "(SELECT id FROM users WHERE organization_id = $1 "
                    "AND external_id LIKE 'remote-agent:%')",
                    auth_user["organization_id"],
                )
                await conn.execute(
                    "DELETE FROM users WHERE organization_id = $1 "
                    "AND external_id LIKE 'remote-agent:%'",
                    auth_user["organization_id"],
                )
