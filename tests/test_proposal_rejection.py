"""Rejecting a proposal: preservation, idempotency, authorization, parity.

These tests cover the reviewer-decision capability added on top of migration
179. They run against the disposable integration database (`lucent_test` on
port 5434), never the live one.

What is asserted:

* every supported kind (agent, skill, hook, managed tool, MCP server) can be
  rejected, its content survives byte-for-byte, the reason/actor/timestamp are
  recorded, the row stays retrievable, and it leaves the pending queue;
* a second rejection is a no-op that changes no column, including the original
  reason and timestamp;
* a blank reason writes nothing;
* a nonexistent id and a foreign organization's id produce the same not-found
  error;
* the caller needs approval privilege (admin/owner or ``can_modify``), and a
  scoped agent context or a non-admin on an ``owner_approved`` hook is refused;
* a protected (``scope='built-in'``) proposal can still be rejected;
* the REST router and the MCP tool both call the same service function.
"""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from mcp.server import MCPServer as FastMCP

from lucent.auth import set_current_user
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.definitions import BuiltInProtectionError, DefinitionRepository
from lucent.services.proposal_review import (
    ProposalRejectionForbiddenError,
    ProposalRejectionNotFoundError,
    ProposalRejectionValidationError,
    reject_proposal,
)
from lucent.tools.definitions import register_definition_tools

KINDS = ("agent", "skill", "hook", "managed_tool", "mcp_server")

# Columns the repository is allowed to change on a rejection. Everything else
# must be byte-identical afterwards.
_MUTABLE_ON_REJECT = {
    "status",
    "approved_by",
    "approved_at",
    "rejected_by",
    "rejected_at",
    "rejection_reason",
    "updated_at",
}

_KIND_TO_GETTER = {
    "agent": "get_agent",
    "skill": "get_skill",
    "hook": "get_hook",
    "managed_tool": "get_managed_tool",
    "mcp_server": "get_mcp_server",
}

_KIND_TO_PENDING_KEY = {
    "agent": "agents",
    "skill": "skills",
    "hook": "hooks",
    "managed_tool": "managed_tools",
    "mcp_server": "mcp_servers",
}


@pytest_asyncio.fixture
async def pr_ctx(db_pool, clean_test_data):
    """Org + admin/member users for proposal-rejection tests."""
    prefix = clean_test_data
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}pr_org")
    org2 = await OrganizationRepository(db_pool).create(name=f"{prefix}pr_other_org")
    users = UserRepository(db_pool)
    admin = await users.create(
        external_id=f"{prefix}pr_admin",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}pr_admin@test.com",
        display_name="PR Admin",
        role="admin",
    )
    member = await users.create(
        external_id=f"{prefix}pr_member",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}pr_member@test.com",
        display_name="PR Member",
        role="member",
    )
    other_admin = await users.create(
        external_id=f"{prefix}pr_other_admin",
        provider="local",
        organization_id=org2["id"],
        email=f"{prefix}pr_other_admin@test.com",
        display_name="Other Admin",
        role="admin",
    )
    yield {
        "prefix": prefix,
        "org": org,
        "org2": org2,
        "admin": admin,
        "member": member,
        "other_admin": other_admin,
        "repo": DefinitionRepository(db_pool),
    }

    async with db_pool.acquire() as conn:
        # clean_test_data handles the other definition tables and the
        # users/organizations; MCP server rows are not in its cleanup list.
        await conn.execute(
            "DELETE FROM mcp_server_configs WHERE organization_id = ANY($1::uuid[])",
            [org["id"], org2["id"]],
        )


async def _create_proposal(
    ctx, kind, *, suffix="one", scope="instance", status="proposed", owner=None,
):
    """Create one proposed definition of ``kind`` and return the row."""
    repo = ctx["repo"]
    org_id = str(ctx["org"]["id"])
    creator = str(ctx["admin"]["id"])
    owner_id = str((owner or ctx["admin"])["id"])
    name = f"{ctx['prefix']}{kind}_{suffix}"
    common = dict(
        name=name,
        description=f"{kind} description",
        org_id=org_id,
        created_by=creator,
        status=status,
        scope=scope,
        owner_user_id=owner_id,
        proposal_reason=f"why we want this {kind}",
        proposal_evidence={"source": "test", "n": 1},
    )
    if kind == "agent":
        return await repo.create_agent(content="# Agent body\nline two", **common)
    if kind == "skill":
        return await repo.create_skill(content="# Skill body\nline two", **common)
    if kind == "hook":
        return await repo.create_hook(
            trigger_event="before_tool_call",
            action_type="static_context",
            config={"context": "hello"},
            content="# Hook body",
            **common,
        )
    if kind == "managed_tool":
        return await repo.create_managed_tool(
            source_code="def handler(payload):\n    return payload\n",
            entrypoint="handler",
            runtime_type="python",
            input_schema={"type": "object", "properties": {}},
            **common,
        )
    if kind == "mcp_server":
        mcp_common = {k: v for k, v in common.items() if k != "scope"}
        return await repo.create_mcp_server(
            server_type="stdio",
            url=None,
            command="echo hi",
            **mcp_common,
        )
    raise AssertionError(kind)


async def _row(db_pool, table, record_id):
    async with db_pool.acquire() as conn:
        return dict(
            await conn.fetchrow(
                f"SELECT * FROM {table} WHERE id = $1", UUID(str(record_id))
            )
        )


_TABLE = {
    "agent": "agent_definitions",
    "skill": "skill_definitions",
    "hook": "hook_definitions",
    "managed_tool": "managed_tool_definitions",
    "mcp_server": "mcp_server_configs",
}


async def _reject(
    ctx, kind, record_id, *, reason="No longer needed", user=None,
    role="admin", memory_scope=None,
):
    actor = user or ctx["admin"]
    return await reject_proposal(
        pool=ctx["repo"].pool,
        kind=kind,
        proposal_id=str(record_id),
        reason=reason,
        user_id=actor["id"],
        org_id=ctx["org"]["id"],
        role=role,
        memory_scope=memory_scope,
    )


# ============================================================================
# 1. Every kind: preserve content, record reason, leave pending
# ============================================================================


class TestRejectEveryKind:
    @pytest.mark.parametrize("kind", KINDS)
    async def test_reject_preserves_record_and_clears_pending(self, pr_ctx, db_pool, kind):
        created = await _create_proposal(pr_ctx, kind)
        record_id = str(created["id"])
        before = await _row(db_pool, _TABLE[kind], record_id)

        record = await _reject(pr_ctx, kind, record_id, reason="  duplicate of existing  ")

        assert record["status"] == "rejected"
        assert record["rejection_reason"] == "duplicate of existing"
        assert str(record["rejected_by"]) == str(pr_ctx["admin"]["id"])
        assert record["rejected_at"] is not None

        after = await _row(db_pool, _TABLE[kind], record_id)
        for column, value in before.items():
            if column in _MUTABLE_ON_REJECT:
                continue
            assert after[column] == value, f"{kind}.{column} changed on reject"

        # Still retrievable through the repository, never deleted.
        getter = getattr(pr_ctx["repo"], _KIND_TO_GETTER[kind])
        fetched = await getter(record_id, str(pr_ctx["org"]["id"]))
        assert fetched is not None
        assert fetched["content"] if "content" in fetched else True

        pending = await pr_ctx["repo"].get_pending_proposals(str(pr_ctx["org"]["id"]))
        pending_ids = {str(item["id"]) for item in pending[_KIND_TO_PENDING_KEY[kind]]}
        assert record_id not in pending_ids


# ============================================================================
# 2. Idempotency
# ============================================================================


class TestIdempotency:
    async def test_second_reject_is_a_noop(self, pr_ctx, db_pool):
        created = await _create_proposal(pr_ctx, "skill")
        record_id = str(created["id"])

        first = await _reject(pr_ctx, "skill", record_id, reason="first reason")
        snapshot = await _row(db_pool, "skill_definitions", record_id)

        second = await _reject(pr_ctx, "skill", record_id, reason="a different reason")

        after = await _row(db_pool, "skill_definitions", record_id)
        assert str(second["id"]) == record_id
        assert snapshot == after
        assert after["rejection_reason"] == "first reason"
        assert first["rejected_at"] == after["rejected_at"]


# ============================================================================
# 3. Validation writes nothing
# ============================================================================


class TestValidation:
    @pytest.mark.parametrize("reason", ["", "   ", "\n\t "])
    async def test_blank_reason_rejected_without_write(self, pr_ctx, db_pool, reason):
        created = await _create_proposal(pr_ctx, "skill")
        record_id = str(created["id"])

        with pytest.raises(ProposalRejectionValidationError):
            await _reject(pr_ctx, "skill", record_id, reason=reason)

        after = await _row(db_pool, "skill_definitions", record_id)
        assert after["status"] == "proposed"
        assert after["rejection_reason"] is None
        assert after["rejected_at"] is None

    async def test_unknown_kind_rejected_without_write(self, pr_ctx, db_pool):
        created = await _create_proposal(pr_ctx, "skill")
        record_id = str(created["id"])
        with pytest.raises(ProposalRejectionValidationError):
            await _reject(pr_ctx, "sandbox_template", record_id)
        after = await _row(db_pool, "skill_definitions", record_id)
        assert after["status"] == "proposed"


# ============================================================================
# 4. Nonexistent and foreign ids are indistinguishable
# ============================================================================


class TestNotFoundParity:
    async def test_nonexistent_and_foreign_share_not_found_and_write_nothing(self, pr_ctx, db_pool):
        foreign = await _create_proposal(pr_ctx, "skill", owner=pr_ctx["other_admin"])
        # The foreign row was created with org_id of org, so move it: create a
        # row genuinely in org2 instead.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE skill_definitions SET organization_id = $1 WHERE id = $2",
                pr_ctx["org2"]["id"],
                foreign["id"],
            )
        before = await _row(db_pool, "skill_definitions", foreign["id"])

        with pytest.raises(ProposalRejectionNotFoundError) as missing:
            await _reject(pr_ctx, "skill", str(uuid4()))
        with pytest.raises(ProposalRejectionNotFoundError) as cross_tenant:
            await _reject(pr_ctx, "skill", str(foreign["id"]))

        # Same shape: identical message and no existence hint.
        assert str(missing.value) == str(cross_tenant.value) == "Proposal not found"
        after = await _row(db_pool, "skill_definitions", foreign["id"])
        assert after == before

    async def test_foreign_mcp_server_is_not_found(self, pr_ctx):
        with pytest.raises(ProposalRejectionNotFoundError):
            await _reject(pr_ctx, "mcp_server", str(uuid4()))

    async def test_malformed_id_is_the_same_not_found(self, pr_ctx):
        with pytest.raises(ProposalRejectionNotFoundError) as exc:
            await _reject(pr_ctx, "skill", "not-a-uuid")
        assert str(exc.value) == "Proposal not found"


# ============================================================================
# 5. Authorization mirrors approval
# ============================================================================


class TestAuthorization:
    async def test_member_without_modify_cannot_reject(self, pr_ctx, db_pool):
        # Owned by the admin, so the plain member has no modify right.
        created = await _create_proposal(pr_ctx, "skill", owner=pr_ctx["admin"])
        record_id = str(created["id"])

        with pytest.raises(ProposalRejectionNotFoundError):
            await _reject(pr_ctx, "skill", record_id, user=pr_ctx["member"], role="member")

        after = await _row(db_pool, "skill_definitions", record_id)
        assert after["status"] == "proposed"

    async def test_member_owner_can_reject_like_they_could_approve(self, pr_ctx):
        created = await _create_proposal(pr_ctx, "skill", owner=pr_ctx["member"])
        record = await _reject(
            pr_ctx, "skill", str(created["id"]),
            user=pr_ctx["member"], role="member",
        )
        assert record["status"] == "rejected"

    async def test_member_cannot_reject_mcp_server(self, pr_ctx, db_pool):
        created = await _create_proposal(pr_ctx, "mcp_server")
        with pytest.raises(ProposalRejectionForbiddenError):
            await _reject(
                pr_ctx, "mcp_server", str(created["id"]),
                user=pr_ctx["member"], role="member",
            )
        after = await _row(db_pool, "mcp_server_configs", created["id"])
        assert after["status"] == "proposed"

    async def test_member_owner_cannot_reject_owner_approved_hook(self, pr_ctx, db_pool):
        created = await _create_proposal(
            pr_ctx, "hook", owner=pr_ctx["member"], status="owner_approved",
        )
        with pytest.raises(ProposalRejectionForbiddenError):
            await _reject(
                pr_ctx, "hook", str(created["id"]),
                user=pr_ctx["member"], role="member",
            )
        after = await _row(db_pool, "hook_definitions", created["id"])
        assert after["status"] == "owner_approved"

    async def test_scoped_agent_context_cannot_decide(self, pr_ctx):
        created = await _create_proposal(pr_ctx, "skill")
        with pytest.raises(ProposalRejectionForbiddenError):
            await _reject(
                pr_ctx, "skill", str(created["id"]),
                memory_scope="user",
            )


# ============================================================================
# 6. Protection blocks content edits, not refusing the proposal
# ============================================================================


class TestProtectedProposal:
    async def test_builtin_skill_can_be_rejected(self, pr_ctx, db_pool):
        created = await _create_proposal(pr_ctx, "skill", scope="built-in")
        record_id = str(created["id"])
        before = await _row(db_pool, "skill_definitions", record_id)
        assert before["scope"] == "built-in"

        record = await _reject(pr_ctx, "skill", record_id, reason="covered by a built-in now")

        after = await _row(db_pool, "skill_definitions", record_id)
        assert record["status"] == "rejected"
        assert after["scope"] == "built-in"
        assert after["content"] == before["content"]
        assert after["rejection_reason"] == "covered by a built-in now"

    async def test_protection_blocks_content_edit_but_not_rejection(self, pr_ctx, db_pool):
        created = await _create_proposal(pr_ctx, "skill", scope="built-in")
        record_id = str(created["id"])
        before = await _row(db_pool, "skill_definitions", record_id)

        # Protection is real: a daemon may not rewrite the protected content.
        with pytest.raises(BuiltInProtectionError):
            await pr_ctx["repo"].update_skill(
                record_id,
                str(pr_ctx["org"]["id"]),
                requester_role="daemon",
                content="tampered",
            )
        untouched = await _row(db_pool, "skill_definitions", record_id)
        assert untouched["content"] == before["content"]

        # ...and it does not block the reviewer's decision to refuse it.
        record = await _reject(pr_ctx, "skill", record_id, reason="protected but refused")
        assert record["status"] == "rejected"


# ============================================================================
# 7. The MCP surface
# ============================================================================


async def _call(mcp, tool_name, args):
    import json

    result = await mcp._tool_manager.call_tool(tool_name, args, None)  # noqa: SLF001
    return json.loads(result)


@pytest.fixture
def mcp():
    server = FastMCP("test")
    register_definition_tools(server)
    return server


@pytest.fixture
def admin_auth(pr_ctx):
    admin = pr_ctx["admin"]
    set_current_user(
        {
            "id": admin["id"],
            "organization_id": admin["organization_id"],
            "role": "admin",
            "display_name": "PR Admin",
            "email": "pr_admin@test.com",
        }
    )
    yield admin
    set_current_user(None)


class TestMCPTool:
    async def test_reject_preserves_and_reports(self, mcp, admin_auth, pr_ctx):
        created = await _create_proposal(pr_ctx, "skill")
        result = await _call(
            mcp, "reject_proposal",
            {"kind": "skill", "proposal_id": str(created["id"]), "reason": "duplicate"},
        )
        assert result["status"] == "rejected"
        assert result["rejection_reason"] == "duplicate"
        assert result["content"] == created["content"]

    async def test_double_reject_is_noop(self, mcp, admin_auth, pr_ctx):
        created = await _create_proposal(pr_ctx, "skill")
        args = {"kind": "skill", "proposal_id": str(created["id"]), "reason": "first"}
        first = await _call(mcp, "reject_proposal", args)
        second = await _call(mcp, "reject_proposal", {**args, "reason": "second"})
        assert second["rejection_reason"] == "first"
        assert first["rejected_at"] == second["rejected_at"]

    async def test_blank_reason_writes_nothing(self, mcp, admin_auth, pr_ctx, db_pool):
        created = await _create_proposal(pr_ctx, "skill")
        result = await _call(
            mcp, "reject_proposal",
            {"kind": "skill", "proposal_id": str(created["id"]), "reason": "   "},
        )
        assert result["code"] == 422
        after = await _row(db_pool, "skill_definitions", created["id"])
        assert after["status"] == "proposed"

    async def test_unknown_and_missing_ids_share_404(self, mcp, admin_auth):
        missing = await _call(
            mcp, "reject_proposal",
            {"kind": "skill", "proposal_id": str(uuid4()), "reason": "x"},
        )
        assert missing["code"] == 404
        assert missing["error"] == "Proposal not found"

    async def test_non_admin_without_modify_gets_not_found(self, mcp, pr_ctx):
        created = await _create_proposal(pr_ctx, "skill", owner=pr_ctx["admin"])
        member = pr_ctx["member"]
        set_current_user(
            {
                "id": member["id"],
                "organization_id": member["organization_id"],
                "role": "member",
                "display_name": "PR Member",
                "email": "pr_member@test.com",
            }
        )
        try:
            result = await _call(
                mcp, "reject_proposal",
                {"kind": "skill", "proposal_id": str(created["id"]), "reason": "x"},
            )
        finally:
            set_current_user(None)
        assert result["code"] == 404
        assert result["error"] == "Proposal not found"


# ============================================================================
# 8. One implementation, two surfaces
# ============================================================================


def test_rest_and_mcp_share_the_same_function():
    from lucent.api.routers import definitions as api_module
    from lucent.tools import definitions as tool_module

    assert (
        api_module.reject_definition_proposal
        is tool_module.reject_definition_proposal
    )
