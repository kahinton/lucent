"""Has-work gate at the model boundary.

The gate must (a) run before any LLM session for the two model-backed
built-ins, (b) reuse the existing predicates with the row's own
``schedule_id``, and (c) fail closed whenever the predicate cannot be
evaluated. These tests pin all three.
"""

from __future__ import annotations

from uuid import UUID

import pytest

import daemon.runtime.has_work_gate as gate_module
from daemon.daemon import LucentDaemon
from daemon.runtime.has_work_gate import (
    GateDecision,
    evaluate_org_gate,
    evaluate_task_gate,
)


class _FakeRepo:
    def __init__(
        self,
        *,
        owner_row=None,
        org_rows=None,
        has_work: bool | None = True,
        predicate_error: Exception | None = None,
        lookup_error: Exception | None = None,
    ):
        self.owner_row = owner_row
        self.org_rows = org_rows if org_rows is not None else []
        self.has_work = has_work
        self.predicate_error = predicate_error
        self.lookup_error = lookup_error
        self.predicate_calls: list[dict] = []

    async def find_built_in_schedule_for_owner(self, _org_id, *, user_id, builtin_key):
        if self.lookup_error:
            raise self.lookup_error
        return self.owner_row

    async def find_built_in_schedules_for_org(self, _org_id, *, builtin_key):
        if self.lookup_error:
            raise self.lookup_error
        return self.org_rows

    async def built_in_schedule_has_work(
        self, title, org_id, *, builtin_key=None, schedule_id=None, user_id=None
    ):
        self.predicate_calls.append(
            {
                "title": title,
                "org_id": org_id,
                "builtin_key": builtin_key,
                "schedule_id": schedule_id,
            }
        )
        if self.predicate_error:
            raise self.predicate_error
        return self.has_work


def _install_repo(monkeypatch, repo):
    monkeypatch.setattr(
        gate_module, "_repository", _async_return(repo)
    )


def _async_return(value):
    async def _inner():
        return value

    return _inner


# ── task gate: identification and fail-closed behaviour ────────────────────


@pytest.mark.asyncio
async def test_non_builtin_title_is_not_gated(monkeypatch):
    async def _explode():
        raise AssertionError("repo must not be consulted for a user workflow")

    monkeypatch.setattr(gate_module, "_repository", _explode)

    decision = await evaluate_task_gate(
        org_id="org-1", user_id="user-1", title="Summarize market data"
    )

    assert decision.gated is False
    assert decision.allows_session is True


@pytest.mark.asyncio
async def test_missing_owner_context_fails_closed(monkeypatch):
    async def _explode():
        raise AssertionError("repo must not be consulted without an owner")

    monkeypatch.setattr(gate_module, "_repository", _explode)

    decision = await evaluate_task_gate(
        org_id=None, user_id=None, title="Learning Extraction"
    )

    assert decision.gated is True
    assert decision.allows_session is False
    assert decision.reason == "missing_schedule_id"


@pytest.mark.asyncio
async def test_missing_schedule_row_fails_closed(monkeypatch):
    repo = _FakeRepo(owner_row=None)
    _install_repo(monkeypatch, repo)

    decision = await evaluate_task_gate(
        org_id="org-1", user_id="user-1", title="Learning Extraction"
    )

    assert decision.allows_session is False
    assert decision.reason == "missing_schedule_id"
    assert repo.predicate_calls == []


@pytest.mark.asyncio
async def test_lookup_exception_fails_closed(monkeypatch):
    repo = _FakeRepo(lookup_error=RuntimeError("db down"))
    _install_repo(monkeypatch, repo)

    decision = await evaluate_task_gate(
        org_id="org-1", user_id="user-1", title="Cognitive Planning"
    )

    assert decision.allows_session is False
    assert decision.reason == "gate_error"
    assert "RuntimeError" in (decision.error or "")


@pytest.mark.asyncio
async def test_predicate_exception_fails_closed(monkeypatch):
    repo = _FakeRepo(
        owner_row={
            "id": "sched-1",
            "title": "Learning Extraction",
            "builtin_key": "learning_extraction",
        },
        predicate_error=RuntimeError("predicate blew up"),
    )
    _install_repo(monkeypatch, repo)

    decision = await evaluate_task_gate(
        org_id="org-1", user_id="user-1", title="Learning Extraction"
    )

    assert decision.allows_session is False
    assert decision.reason == "gate_error"
    assert decision.schedule_id == "sched-1"


@pytest.mark.asyncio
async def test_no_work_skips_with_schedule_id(monkeypatch):
    repo = _FakeRepo(
        owner_row={
            "id": "sched-42",
            "title": "Learning Extraction",
            "builtin_key": "learning_extraction",
        },
        has_work=False,
    )
    _install_repo(monkeypatch, repo)

    decision = await evaluate_task_gate(
        org_id="org-1", user_id="user-1", title="Learning Extraction"
    )

    assert decision.allows_session is False
    assert decision.reason == "no_eligible_work"
    # The row id must scope the window; None silently widens it to 7 days.
    assert repo.predicate_calls[0]["schedule_id"] == "sched-42"
    payload = decision.skip_payload(task_id="t-1")
    assert payload["event_type"] == "builtin_gate.skipped"
    assert payload["candidate_count"] == 0
    assert payload["task_id"] == "t-1"


@pytest.mark.asyncio
async def test_has_work_allows_session(monkeypatch):
    repo = _FakeRepo(
        owner_row={
            "id": "sched-7",
            "title": "Cognitive Planning",
            "builtin_key": "cognitive_planning",
        },
        has_work=True,
    )
    _install_repo(monkeypatch, repo)

    decision = await evaluate_task_gate(
        org_id="org-1", user_id="user-1", title="Cognitive Planning"
    )

    assert decision.gated is True
    assert decision.allows_session is True
    assert repo.predicate_calls[0]["schedule_id"] == "sched-7"


# ── org-wide direct-loop gate ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_org_gate_missing_rows_fails_closed(monkeypatch):
    _install_repo(monkeypatch, _FakeRepo(org_rows=[]))

    decision = await evaluate_org_gate(
        org_id="org-1", builtin_key="learning_extraction"
    )

    assert decision.allows_session is False
    assert decision.reason == "missing_schedule_id"


@pytest.mark.asyncio
async def test_org_gate_any_row_with_work_allows(monkeypatch):
    repo = _FakeRepo(
        org_rows=[
            {"id": "s1", "title": "Learning Extraction", "builtin_key": "learning_extraction"},
        ],
        has_work=True,
    )
    _install_repo(monkeypatch, repo)

    decision = await evaluate_org_gate(
        org_id="org-1", builtin_key="learning_extraction"
    )

    assert decision.allows_session is True
    assert repo.predicate_calls[0]["schedule_id"] == "s1"


@pytest.mark.asyncio
async def test_org_gate_all_false_skips(monkeypatch):
    repo = _FakeRepo(
        org_rows=[
            {"id": "s1", "title": "Learning Extraction", "builtin_key": "learning_extraction"},
        ],
        has_work=False,
    )
    _install_repo(monkeypatch, repo)

    decision = await evaluate_org_gate(
        org_id="org-1", builtin_key="learning_extraction"
    )

    assert decision.allows_session is False
    assert decision.reason == "no_eligible_work"


@pytest.mark.asyncio
async def test_org_gate_error_on_one_row_with_no_work_fails_closed(monkeypatch):
    class _MixedRepo(_FakeRepo):
        async def built_in_schedule_has_work(
            self, title, org_id, *, builtin_key=None, schedule_id=None, user_id=None
        ):
            if schedule_id == "s1":
                raise RuntimeError("unreadable")
            return False

    _install_repo(
        monkeypatch,
        _MixedRepo(
            org_rows=[
                {"id": "s1", "title": "Learning Extraction", "builtin_key": "learning_extraction"},
                {"id": "s2", "title": "Learning Extraction", "builtin_key": "learning_extraction"},
            ]
        ),
    )

    decision = await evaluate_org_gate(
        org_id="org-1", builtin_key="learning_extraction"
    )

    assert decision.allows_session is False
    assert decision.reason == "gate_error"


@pytest.mark.asyncio
async def test_org_gate_unreadable_org_fails_closed():
    decision = await evaluate_org_gate(org_id=None, builtin_key="cognitive_planning")

    assert decision.allows_session is False
    assert decision.reason == "unreadable_org"


# ── dispatcher boundary: no session opens when the gate says no work ───────


async def _run_dispatch_for_builtin_task(monkeypatch, decision: GateDecision):
    """Drive one agent task titled like a built-in through the dispatcher."""
    import daemon.daemon as daemon_module

    daemon = LucentDaemon()
    daemon.instance_id = "instance-gate-test"
    task_id = "11111111-1111-1111-1111-111111111111"
    request_id = "22222222-2222-2222-2222-222222222222"
    org_id = "33333333-3333-3333-3333-333333333333"
    user_id = "44444444-4444-4444-4444-444444444444"
    agent_id = "55555555-5555-5555-5555-555555555555"
    calls = {"sessions": 0, "completed": [], "events": []}

    async def _pending():
        return [
            {
                "id": UUID(task_id),
                "request_id": UUID(request_id),
                "organization_id": UUID(org_id),
                "title": "Learning Extraction",
                "description": "Extract lessons.",
                "agent_type": "reflection",
                "requesting_user_id": UUID(user_id),
            }
        ]

    async def _allow_gate(**_kwargs):
        return decision

    async def _claim(claim_task_id, _instance_id):
        return {"id": claim_task_id}

    async def _start(task_id_, **_kwargs):
        return {"ok": True}

    async def _complete(task_id_, result, **kwargs):
        calls["completed"].append((task_id_, result, kwargs))
        return {"id": task_id_}

    async def _event(task_id_, event_type, detail=None, metadata=None):
        calls["events"].append((event_type, detail, metadata))
        return {"ok": True}

    async def _run_session(*_args, **_kwargs):
        calls["sessions"] += 1
        return "should not happen" if not decision.allows_session else "done"

    async def _agent(**_kwargs):
        return {"id": agent_id, "name": "reflection", "content": "agent"}

    async def _model_for_owner(**_kwargs):
        return "test-model", "test model"

    async def _empty(*_args, **_kwargs):
        return []

    async def _prompt(*_args, **_kwargs):
        return "system prompt"

    async def _mint(**_kwargs):
        return "hs_scoped"

    async def _noop(*_args, **_kwargs):
        return None

    async def _ctx(_request_id):
        return "", ""

    async def _request(_request_id):
        return {"id": _request_id, "title": "[Scheduled] Learning Extraction"}

    async def _true(*_args):
        return True

    async def _none(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_ensure_request_review_tasks", _noop)
    monkeypatch.setattr(daemon, "_task_matches_bound_org", _true)
    monkeypatch.setattr(daemon, "run_session", _run_session)
    monkeypatch.setattr(
        "daemon.runtime.has_work_gate.evaluate_task_gate", _allow_gate
    )
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_pending_tasks", _pending)
    monkeypatch.setattr("daemon.daemon.RequestAPI.claim_task", _claim)
    monkeypatch.setattr(
        "daemon.daemon.RequestAPI.update_task_model_settings", _none
    )
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_request_context", _ctx)
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_request", _request)
    monkeypatch.setattr("daemon.daemon.RequestAPI.add_event", _event)
    monkeypatch.setattr("daemon.daemon.RequestAPI.start_task", _start)
    monkeypatch.setattr("daemon.daemon.RequestAPI.complete_task", _complete)
    monkeypatch.setattr("daemon.daemon.RequestAPI.fail_task", _noop)
    monkeypatch.setattr("daemon.daemon.load_accessible_agent", _agent)
    monkeypatch.setattr("daemon.daemon.load_accessible_skills_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.load_accessible_mcp_servers_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.load_accessible_hooks_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.load_accessible_managed_tools_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.build_subagent_prompt", _prompt)
    monkeypatch.setattr("daemon.daemon._mint_scoped_api_key", _mint)
    monkeypatch.setattr("daemon.daemon._select_model_for_user", _model_for_owner)
    monkeypatch.setattr(daemon_module, "MCP_CONFIG", {})

    await daemon._dispatch_tracked_tasks(max_tasks=1)
    return calls


@pytest.mark.asyncio
async def test_dispatch_skips_session_when_gate_reports_no_work(monkeypatch):
    decision = GateDecision(
        gated=True,
        has_work=False,
        reason="no_eligible_work",
        builtin_key="learning_extraction",
        schedule_id="sched-1",
    )

    calls = await _run_dispatch_for_builtin_task(monkeypatch, decision)

    assert calls["sessions"] == 0
    assert len(calls["completed"]) == 1
    _, result, kwargs = calls["completed"][0]
    assert "no_eligible_work" in result
    assert kwargs["result_summary"].startswith("Built-in learning_extraction skipped")
    gate_events = [e for e in calls["events"] if e[0] == "builtin_gate_skipped"]
    assert len(gate_events) == 1
    assert gate_events[0][2]["reason"] == "no_eligible_work"


@pytest.mark.asyncio
async def test_dispatch_runs_session_when_gate_reports_work(monkeypatch):
    decision = GateDecision(
        gated=True,
        has_work=True,
        reason="has_work",
        builtin_key="learning_extraction",
        schedule_id="sched-1",
    )

    calls = await _run_dispatch_for_builtin_task(monkeypatch, decision)

    assert calls["sessions"] == 1


# ── schedule-row resolution (DB) ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_find_built_in_schedule_for_owner_is_owner_and_key_scoped(
    db_pool, test_user
):
    from lucent.db.schedules import ScheduleRepository

    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    repo = ScheduleRepository(db_pool)

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO schedules (
                title, organization_id, description, agent_type,
                schedule_type, interval_seconds, next_run_at,
                user_id, is_system, builtin_key, enabled, trigger_type
            )
            VALUES (
                'Learning Extraction', $1::uuid, 'test', 'reflection',
                'interval', 3600, now(),
                $2::uuid, true, 'learning_extraction', true, 'schedule'
            )
            """,
            org_id,
            user_id,
        )

    row = await repo.find_built_in_schedule_for_owner(
        org_id, user_id=user_id, builtin_key="learning_extraction"
    )
    assert row is not None
    assert row["builtin_key"] == "learning_extraction"
    # The id is the whole point: it scopes the predicate's time window.
    assert row["id"] is not None

    # A different key must not resolve to this row.
    assert (
        await repo.find_built_in_schedule_for_owner(
            org_id, user_id=user_id, builtin_key="cognitive_planning"
        )
        is None
    )

    # Org-wide enumeration sees the same row.
    rows = await repo.find_built_in_schedules_for_org(
        org_id, builtin_key="learning_extraction"
    )
    assert [str(item["id"]) for item in rows] == [str(row["id"])]
    assert (
        await repo.find_built_in_schedules_for_org(
            org_id, builtin_key="cognitive_planning"
        )
        == []
    )

