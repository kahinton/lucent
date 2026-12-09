"""Proposal dedup: one row per idea, deterministic and concurrency-safe.

The comparison is mechanical (normalized name, content fingerprint, evidence
facts) so it can be tested with fixed inputs and never calls a model. These
tests run against the disposable integration database (``lucent_test`` on
port 5434), never the live one.

Covered decisions, one per required outcome:

* equivalent attempt twice -> ``existing``, one row, nothing mutated;
* same subject with materially more evidence -> ``updated``, one row, original
  ``created_at``/``created_by`` preserved, merge recorded per attempt;
* rejected then re-proposed with no new evidence -> ``suppressed``, zero new
  rows, the earlier rejection and reason are named;
* rejected then re-proposed with new evidence -> ``created``, one new row that
  references the prior rejection;
* two concurrent identical attempts -> exactly one row.

Plus pure unit tests for the comparison helpers and a hook case proving that
two config-only hooks (empty content) are not collapsed by the content
fingerprint.
"""

import asyncio
import json

import pytest_asyncio
from mcp.server import MCPServer as FastMCP

from lucent.auth import set_current_user
from lucent.db.definitions import (
    DefinitionRepository,
    _materially_new_evidence,
    _normalize_proposal_name,
    _proposal_content_fingerprint,
)
from lucent.tools.tool_audit import register_tool_audit_tools

# ── Pure comparison helpers (no database, fixed inputs) ──────────────────


class TestComparisonHelpers:
    def test_normalize_name_collapses_case_space_and_version(self):
        assert _normalize_proposal_name("  MCP Tool  CALLS ") == "mcp tool calls"
        assert _normalize_proposal_name("mcp-tool-call-contracts-v2") == (
            "mcp-tool-call-contracts"
        )
        assert _normalize_proposal_name("mcp-tool-call-contracts_v3") == (
            "mcp-tool-call-contracts"
        )
        assert _normalize_proposal_name("mcp-tool-call-contracts") == (
            "mcp-tool-call-contracts"
        )

    def test_content_fingerprint_ignores_line_endings_and_trailing_space(self):
        a = "# Body\nline one  \nline two\n"
        b = "# Body\r\nline one\r\nline two"
        assert _proposal_content_fingerprint(a) == _proposal_content_fingerprint(b)

    def test_content_fingerprint_is_empty_for_empty_content(self):
        assert _proposal_content_fingerprint("") == ""
        assert _proposal_content_fingerprint("   \n ") == ""

    def test_materially_new_evidence_detects_new_facts(self):
        old = {"failure": "timeout", "count": 3}
        assert _materially_new_evidence(old, old) == []
        added = _materially_new_evidence(
            {"failure": "timeout", "count": 3, "reproduced_on": "mac"}, old,
        )
        assert added == ['reproduced_on="mac"']

    def test_materially_new_evidence_ignores_bookkeeping_history(self):
        existing = {"failure": "timeout", "_proposal_history": [{"attempt": 1}]}
        assert _materially_new_evidence({"failure": "timeout"}, existing) == []


# ── Fixtures ─────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def dd_ctx(db_pool, test_user):
    return {
        "repo": DefinitionRepository(db_pool),
        "pool": db_pool,
        "org_id": str(test_user["organization_id"]),
        "user_id": str(test_user["id"]),
    }


async def _create_skill(ctx, *, name, content="body", evidence=None):
    return await ctx["repo"].create_skill(
        name=name,
        description="dedup test",
        content=content,
        org_id=ctx["org_id"],
        created_by=ctx["user_id"],
        proposal_reason="repeated failure observed",
        proposal_evidence=evidence if evidence is not None else {"failure": "boom"},
    )


async def _skill_rows(ctx, *, name):
    async with ctx["pool"].acquire() as conn:
        return await conn.fetch(
            "SELECT * FROM skill_definitions "
            "WHERE organization_id = $1 AND name = $2 ORDER BY created_at",
            ctx["org_id"], name,
        )


# ── Outcome 1: equivalent twice -> existing, one row ─────────────────────


class TestEquivalentAttempt:
    async def test_second_attempt_returns_existing_and_inserts_nothing(self, dd_ctx):
        first = await _create_skill(dd_ctx, name="dedup-existing")
        assert first["proposal_outcome"] == "created"
        first_id = str(first["id"])

        second = await _create_skill(dd_ctx, name="dedup-existing")

        assert second["proposal_outcome"] == "existing"
        assert str(second["id"]) == first_id
        assert second["dedup"]["matched_by"] == "name_and_content"
        # Nothing was modified.
        assert second["created_at"] == first["created_at"]
        assert second["created_by"] == first["created_by"]
        rows = await _skill_rows(dd_ctx, name="dedup-existing")
        assert len(rows) == 1

    async def test_version_suffix_is_the_same_subject(self, dd_ctx):
        first = await _create_skill(dd_ctx, name="dedup-v1", content="same body")
        second = await _create_skill(dd_ctx, name="dedup-v2", content="same body")
        assert second["proposal_outcome"] == "existing"
        assert str(second["id"]) == str(first["id"])
        assert len(await _skill_rows(dd_ctx, name="dedup-v1")) == 1
        assert len(await _skill_rows(dd_ctx, name="dedup-v2")) == 0


# ── Outcome 2: same subject, more evidence -> update in place ────────────


class TestMoreEvidenceUpdates:
    async def test_merge_preserves_original_row_identity(self, dd_ctx):
        first = await _create_skill(
            dd_ctx, name="dedup-update", evidence={"failure": "boom"},
        )
        first_id = str(first["id"])

        second = await _create_skill(
            dd_ctx,
            name="dedup-update",
            evidence={"failure": "boom", "reproduced_on": "mac", "count": 4},
        )

        assert second["proposal_outcome"] == "updated"
        assert str(second["id"]) == first_id
        # Original timestamp and author survive the update.
        assert second["created_at"] == first["created_at"]
        assert second["created_by"] == first["created_by"]

        evidence = second["proposal_evidence"]
        assert evidence["failure"] == "boom"
        assert evidence["reproduced_on"] == "mac"
        assert evidence["count"] == 4
        history = evidence["_proposal_history"]
        assert len(history) == 1
        assert history[0]["by"] == dd_ctx["user_id"]
        assert 'reproduced_on="mac"' in history[0]["added_evidence"]

        rows = await _skill_rows(dd_ctx, name="dedup-update")
        assert len(rows) == 1
        stored = json.loads(rows[0]["proposal_evidence"])
        assert stored["reproduced_on"] == "mac"

    async def test_repeating_the_same_evidence_after_update_is_existing(self, dd_ctx):
        new_evidence = {"failure": "boom", "reproduced_on": "mac"}
        await _create_skill(dd_ctx, name="dedup-update-twice", evidence={"failure": "boom"})
        updated = await _create_skill(
            dd_ctx, name="dedup-update-twice", evidence=new_evidence,
        )
        assert updated["proposal_outcome"] == "updated"

        again = await _create_skill(
            dd_ctx, name="dedup-update-twice", evidence=new_evidence,
        )
        assert again["proposal_outcome"] == "existing"
        assert len(await _skill_rows(dd_ctx, name="dedup-update-twice")) == 1


# ── Outcome 4: suppression after rejection ───────────────────────────────


class TestRejectionSuppression:
    async def test_reproposal_without_new_evidence_is_suppressed(self, dd_ctx):
        created = await _create_skill(
            dd_ctx, name="dedup-rejected", evidence={"failure": "boom"},
        )
        created_id = str(created["id"])
        await dd_ctx["repo"].reject_skill(
            created_id, dd_ctx["org_id"], dd_ctx["user_id"],
            reason="not actionable yet",
        )

        second = await _create_skill(
            dd_ctx, name="dedup-rejected", evidence={"failure": "boom"},
        )

        assert second["proposal_outcome"] == "suppressed"
        assert second["id"] is None
        assert second["suppressed_by"]["id"] == created_id
        assert second["suppressed_by"]["reason"] == "not actionable yet"
        # Zero new rows; the original rejection is untouched.
        rows = await _skill_rows(dd_ctx, name="dedup-rejected")
        assert len(rows) == 1
        assert rows[0]["status"] == "rejected"

    async def test_reproposal_with_new_evidence_creates_and_references_prior(
        self, dd_ctx,
    ):
        created = await _create_skill(
            dd_ctx, name="dedup-rejected-v2", content="v2 body",
            evidence={"failure": "boom"},
        )
        created_id = str(created["id"])
        await dd_ctx["repo"].reject_skill(
            created_id, dd_ctx["org_id"], dd_ctx["user_id"],
            reason="insufficient evidence",
        )

        # A version-suffixed name is the same subject but a legal new row.
        second = await _create_skill(
            dd_ctx,
            name="dedup-rejected-v3",
            content="v3 body",
            evidence={
                "failure": "boom",
                "reproduced_on": "mac",
                "mechanism": "timeout on cold start",
            },
        )

        assert second["proposal_outcome"] == "created"
        assert str(second["id"]) != created_id
        assert second["status"] == "proposed"
        prior = second["proposal_evidence"]["prior_rejection"]
        assert prior["id"] == created_id
        assert prior["reason"] == "insufficient evidence"

        rows = await _skill_rows(dd_ctx, name="dedup-rejected-v3")
        assert len(rows) == 1
        assert rows[0]["status"] == "proposed"


# ── Concurrency: two simultaneous identical attempts -> one row ──────────


class TestConcurrentAttempts:
    async def test_two_concurrent_identical_attempts_insert_one_row(self, dd_ctx):
        async def attempt():
            return await _create_skill(
                dd_ctx, name="dedup-concurrent", evidence={"failure": "boom"},
            )

        first, second = await asyncio.gather(attempt(), attempt())

        outcomes = sorted([first["proposal_outcome"], second["proposal_outcome"]])
        assert outcomes == ["created", "existing"]
        assert str(first["id"]) == str(second["id"])
        rows = await _skill_rows(dd_ctx, name="dedup-concurrent")
        assert len(rows) == 1


# ── Hooks: empty content must not collapse distinct subjects ─────────────


class TestHookSubjects:
    async def test_config_only_hooks_with_distinct_names_both_create(self, dd_ctx):
        common = dict(
            description="hook dedup",
            trigger_event="before_tool_call",
            action_type="static_context",
            content="",
            config={"text": "context"},
            org_id=dd_ctx["org_id"],
            created_by=dd_ctx["user_id"],
            proposal_reason="repeated failure",
            proposal_evidence={"failure": "boom"},
        )
        first = await dd_ctx["repo"].create_hook(name="dedup-hook-a", **common)
        second = await dd_ctx["repo"].create_hook(name="dedup-hook-b", **common)

        assert first["proposal_outcome"] == "created"
        assert second["proposal_outcome"] == "created"
        assert str(first["id"]) != str(second["id"])


# ── The MCP surface reports the outcome ──────────────────────────────────


class TestProposeToolOutcome:
    @pytest_asyncio.fixture
    async def tool_server(self, dd_ctx):
        server = FastMCP("dedup-test")
        register_tool_audit_tools(server)
        set_current_user({
            "id": dd_ctx["user_id"],
            "organization_id": dd_ctx["org_id"],
            "role": "member",
            "display_name": "Dedup User",
            "email": "dedup@test.com",
        })
        try:
            yield server
        finally:
            set_current_user(None)

    async def _call(self, server, args):
        result = await server._tool_manager.call_tool(  # noqa: SLF001
            "propose_definition_improvement", args, None,
        )
        return json.loads(result)

    async def test_tool_reports_created_then_existing(self, tool_server, dd_ctx):
        args = {
            "definition_type": "skill",
            "name": "dedup-tool",
            "description": "tool",
            "content": "body",
            "proposal_reason": "repeated failure",
            "proposal_evidence": {"failure": "boom"},
        }
        first = await self._call(tool_server, args)
        assert first["outcome"] == "created"
        assert first["id"]

        second = await self._call(tool_server, args)
        assert second["outcome"] == "existing"
        assert second["id"] == first["id"]
        assert "do not retry" in second["note"].lower()
        assert len(await _skill_rows(dd_ctx, name="dedup-tool")) == 1

    async def test_tool_reports_suppressed_after_rejection(self, tool_server, dd_ctx):
        args = {
            "definition_type": "skill",
            "name": "dedup-tool-suppressed",
            "description": "tool",
            "content": "body",
            "proposal_reason": "repeated failure",
            "proposal_evidence": {"failure": "boom"},
        }
        first = await self._call(tool_server, args)
        await dd_ctx["repo"].reject_skill(
            first["id"], dd_ctx["org_id"], dd_ctx["user_id"],
            reason="not worth it",
        )

        second = await self._call(tool_server, args)
        assert second["outcome"] == "suppressed"
        assert second["id"] is None
        assert second["suppressed_by"]["id"] == first["id"]
        assert second["suppressed_by"]["reason"] == "not worth it"
        assert "materially new evidence" in second["note"].lower()
