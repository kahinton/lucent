"""The missing regression assertions: no work means no LLM session.

The diagnosis for request ``a6ad8b67`` found four paths that could open a
model-backed session for the two built-in workflows
(``learning_extraction`` / ``cognitive_planning``):

1. the schedule trigger (``_trigger_schedule_execution``) — materializes a
   request/task, which the dispatcher later turns into a session;
2. the tracked-task dispatcher (``_dispatch_tracked_tasks``) — opened a
   session unconditionally once a task existed;
3. the direct cognitive loop (``run_cognitive_cycle``);
4. the direct autonomic learning loop (``run_learning_extraction``).

The prior hardening suite asserted only that a *run row* said skipped. It never
proved that the session/model boundary was never reached, and it never exercised
the per-owner scope that the pre-per-user code enforced. These tests do both.

Every test drives a production entry point with real scratch-database rows and
instruments the session boundary (``LucentDaemon.run_session``). Nothing here
touches the live application database: ``tests/conftest.py`` pins the session to
the disposable ``lucent-test-db`` on port 5434 and refuses the live one.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from daemon.daemon import LucentDaemon
from lucent.db.schedules import ScheduleRepository

LEARNING = "learning_extraction"
COGNITIVE = "cognitive_planning"
BUILTIN_KEYS = [LEARNING, COGNITIVE]
TITLES = {
    LEARNING: "Learning Extraction",
    COGNITIVE: "Cognitive Planning",
}


# ── scratch-database fixtures ──────────────────────────────────────────────


async def _insert_member(db_pool, org_id: str, prefix: str, label: str) -> str:
    """Insert one human member so an org can hold more than one owner."""
    user_id = uuid4()
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (
                id, organization_id, external_id, provider, email,
                display_name, role
            )
            VALUES ($1::uuid, $2::uuid, $3, 'local', $4, $5, 'member')
            """,
            user_id,
            org_id,
            f"{prefix}{label}",
            f"{prefix}{label}@test.local",
            label,
        )
    return str(user_id)


async def _insert_agent(db_pool, org_id: str, user_id: str, name: str) -> None:
    """A minimal active agent definition, so a pre-fix trigger gets past authoring."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO agent_definitions (
                name, description, content, status, scope,
                organization_id, created_by, owner_user_id
            )
            VALUES ($1, $2, $3, 'active', 'instance', $4::uuid, $5::uuid, $5::uuid)
            ON CONFLICT (name, organization_id) DO UPDATE
            SET status = 'active', updated_at = now()
            """,
            name,
            f"test {name} agent",
            f"{name} agent content",
            org_id,
            user_id,
        )


async def _seed_builtin_schedule(
    db_pool,
    org_id: str,
    user_id: str,
    builtin_key: str,
    *,
    enabled: bool = True,
) -> str:
    """Seed the per-user built-in row the gate resolves by owner + key."""
    schedule_id = uuid4()
    actions = [
        {
            "action_type": "task",
            "title": "Run built-in",
            "description": "Do the built-in work.",
            "agent_type": "code",
        }
    ]
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO schedules (
                id, title, organization_id, description, agent_type,
                schedule_type, interval_seconds, next_run_at,
                user_id, is_system, builtin_key, enabled, trigger_type,
                actions, request_template
            )
            VALUES (
                $1::uuid, $2, $3::uuid, 'test built-in', 'reflection',
                'interval', 3600, now(),
                $4::uuid, true, $5, $6, 'schedule',
                $7::text::jsonb, '{}'::jsonb
            )
            """,
            schedule_id,
            TITLES[builtin_key],
            org_id,
            user_id,
            builtin_key,
            enabled,
            json.dumps(actions),
        )
    return str(schedule_id)


async def _seed_candidate(
    db_pool,
    org_id: str,
    user_id: str,
    builtin_key: str,
    *,
    updated_at: datetime | None = None,
) -> None:
    """Seed one real eligible-work row for the predicate to find."""
    async with db_pool.acquire() as conn:
        if builtin_key == LEARNING:
            await conn.execute(
                """
                INSERT INTO memories (
                    username, type, content, tags, organization_id, user_id,
                    updated_at
                )
                VALUES (
                    (SELECT COALESCE(NULLIF(display_name, ''), NULLIF(email, ''),
                                    id::text)
                     FROM users WHERE id = $2::uuid),
                    'experience', 'validated daemon result',
                    ARRAY['validated']::text[], $1::uuid, $2::uuid,
                    COALESCE($3, now())
                )
                """,
                org_id,
                user_id,
                updated_at,
            )
        else:
            await conn.execute(
                """
                INSERT INTO memories (
                    username, type, content, tags, metadata, organization_id,
                    user_id, updated_at
                )
                VALUES (
                    (SELECT COALESCE(NULLIF(display_name, ''), NULLIF(email, ''),
                                    id::text)
                     FROM users WHERE id = $2::uuid),
                    'goal', 'Active goal for planning', ARRAY[]::text[],
                    '{"status": "active"}'::jsonb, $1::uuid, $2::uuid,
                    COALESCE($3, now())
                )
                """,
                org_id,
                user_id,
                updated_at,
            )


async def _insert_completed_run(
    db_pool, schedule_id: str, completed_at: datetime
) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO schedule_runs (schedule_id, status, started_at, completed_at)
            VALUES ($1::uuid, 'completed', $2, $2)
            """,
            schedule_id,
            completed_at,
        )


async def _ledger_counts(db_pool, org_id: str) -> tuple[int, int]:
    """(token rows, session rows) recorded for the org — the burn meter."""
    async with db_pool.acquire() as conn:
        tokens = await conn.fetchval(
            "SELECT COUNT(*) FROM llm_token_usage WHERE organization_id = $1::uuid",
            org_id,
        )
        sessions = await conn.fetchval(
            "SELECT COUNT(*) FROM llm_sessions WHERE organization_id = $1::uuid",
            org_id,
        )
    return int(tokens or 0), int(sessions or 0)


async def _request_task_counts(db_pool, org_id: str) -> tuple[int, int]:
    async with db_pool.acquire() as conn:
        requests = await conn.fetchval(
            "SELECT COUNT(*) FROM requests WHERE organization_id = $1::uuid", org_id
        )
        tasks = await conn.fetchval(
            "SELECT COUNT(*) FROM tasks WHERE organization_id = $1::uuid", org_id
        )
    return int(requests or 0), int(tasks or 0)


@pytest_asyncio.fixture(autouse=True)
async def _release_schedule_runs(db_pool, test_organization):
    """Delete this org's schedule runs before the shared org cleanup runs.

    ``_delete_test_organizations`` deletes ``requests`` before ``schedules``,
    but ``schedule_runs.request_id`` has no delete action. A pre-fix trigger
    creates exactly that reference (a request from a scheduled run), so without
    this the next test's session-start cleanup fails on the foreign key instead
    of the test failing for its own reason. Teardown order puts this fixture
    ahead of ``clean_test_data`` (it depends on ``test_organization``).
    """
    yield
    org_id = test_organization["id"]
    async with db_pool.acquire() as conn:
        # Runs first: ``schedule_runs.request_id`` has no delete action.
        await conn.execute(
            """
            DELETE FROM schedule_runs
            WHERE schedule_id IN (
                SELECT id FROM schedules WHERE organization_id = $1::uuid
            )
            """,
            org_id,
        )
        # Then the request work a pre-fix trigger materializes. Tasks,
        # task_events, task_outputs and reviews cascade from the request; the
        # shared org cleanup deletes users before requests, so leaving these
        # behind breaks it on ``requests.created_by``.
        await conn.execute(
            "DELETE FROM requests WHERE organization_id = $1::uuid", org_id
        )


# ── path 2: tracked-task dispatcher ────────────────────────────────────────


def _pending_task(org_id: str, user_id: str, builtin_key: str) -> dict:
    return {
        "id": UUID(str(uuid4())),
        "request_id": UUID(str(uuid4())),
        "organization_id": UUID(org_id),
        "title": TITLES[builtin_key],
        "description": "Built-in work.",
        "agent_type": "reflection",
        "requesting_user_id": UUID(user_id),
    }


async def _run_dispatcher(monkeypatch, tasks: list[dict]) -> dict:
    """Drive real ``_dispatch_tracked_tasks`` with the session boundary recorded."""
    daemon = LucentDaemon()
    daemon.instance_id = "instance-has-work-regression"
    calls: dict = {"sessions": [], "events": [], "completed": []}

    async def _pending():
        return tasks

    async def _claim(task_id, _instance_id):
        return {"id": task_id}

    async def _start(task_id, **_kwargs):
        return {"ok": True}

    async def _update_model_settings(*_args, **_kwargs):
        return {"ok": True}

    async def _complete(task_id, result, **kwargs):
        calls["completed"].append((str(task_id), result, kwargs))
        return {"id": task_id}

    async def _event(task_id, event_type, detail=None, metadata=None):
        calls["events"].append((str(task_id), event_type, metadata))
        return {"ok": True}

    async def _run_session(session_name, *args, **kwargs):
        calls["sessions"].append(
            {"name": session_name, "args": args, "kwargs": kwargs}
        )
        return "session output"

    async def _agent(**_kwargs):
        return {"id": str(uuid4()), "name": "reflection", "content": "agent"}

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
        return {"id": _request_id, "title": "[Scheduled] Built-in"}

    async def _true(*_args):
        return True

    monkeypatch.setattr(daemon, "_ensure_request_review_tasks", _noop)
    monkeypatch.setattr(daemon, "_task_matches_bound_org", _true)
    monkeypatch.setattr(daemon, "run_session", _run_session)
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_pending_tasks", _pending)
    monkeypatch.setattr("daemon.daemon.RequestAPI.claim_task", _claim)
    monkeypatch.setattr(
        "daemon.daemon.RequestAPI.update_task_model_settings", _update_model_settings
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
    monkeypatch.setattr("daemon.daemon.MCP_CONFIG", {})

    await daemon._dispatch_tracked_tasks(max_tasks=len(tasks))
    return calls


@pytest.mark.parametrize("builtin_key", BUILTIN_KEYS)
@pytest.mark.asyncio
async def test_dispatch_no_work_opens_no_session_or_token_record(
    db_pool, test_organization, test_user, builtin_key, monkeypatch
):
    """A task with an eligible-looking title but no work must never reach a model."""
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    schedule_id = await _seed_builtin_schedule(db_pool, org_id, user_id, builtin_key)

    calls = await _run_dispatcher(
        monkeypatch, [_pending_task(org_id, user_id, builtin_key)]
    )

    assert calls["sessions"] == [], "the model boundary was reached with no work"
    # Not merely "the run row says skipped": the task is terminally completed by
    # the gate, and only the gate's own audit event exists.
    assert len(calls["completed"]) == 1
    _, result, kwargs = calls["completed"][0]
    assert "no_eligible_work" in result
    assert kwargs["result_summary"].startswith(f"Built-in {builtin_key} skipped")
    gate_events = [e for e in calls["events"] if e[1] == "builtin_gate_skipped"]
    assert len(gate_events) == 1
    assert gate_events[0][2]["schedule_id"] == schedule_id
    assert gate_events[0][2]["reason"] == "no_eligible_work"
    assert await _ledger_counts(db_pool, org_id) == (0, 0)


@pytest.mark.parametrize("builtin_key", BUILTIN_KEYS)
@pytest.mark.asyncio
async def test_dispatch_real_work_opens_exactly_one_session(
    db_pool, test_organization, test_user, builtin_key, monkeypatch
):
    """Companion guard: the gate must not over-correct and suppress real work."""
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    schedule_id = await _seed_builtin_schedule(db_pool, org_id, user_id, builtin_key)
    await _seed_candidate(db_pool, org_id, user_id, builtin_key)

    captured: list[str | None] = []
    original = ScheduleRepository.built_in_schedule_has_work

    async def _recording(self, *args, **kwargs):
        captured.append(kwargs.get("schedule_id"))
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _recording
    )

    calls = await _run_dispatcher(
        monkeypatch, [_pending_task(org_id, user_id, builtin_key)]
    )

    assert len(calls["sessions"]) == 1
    assert calls["sessions"][0]["name"].startswith("reflection-")
    assert calls["completed"] == []
    assert not [e for e in calls["events"] if e[1] == "builtin_gate_skipped"]
    # The gate ran first and used the row's own window; a pre-gate dispatcher
    # opens the session without ever consulting the predicate.
    assert captured == [schedule_id]


@pytest.mark.parametrize("builtin_key", BUILTIN_KEYS)
@pytest.mark.asyncio
async def test_dispatch_passes_the_rows_own_schedule_id_to_the_predicate(
    db_pool, test_organization, test_user, builtin_key, monkeypatch
):
    """The window must be scoped to this schedule's last completed run.

    A gate that calls the predicate without ``schedule_id`` widens ``since`` to
    a flat seven days and answers ``True`` almost always — indistinguishable
    from no gate. This pins the argument to the resolved row.
    """
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    schedule_id = await _seed_builtin_schedule(db_pool, org_id, user_id, builtin_key)

    captured: list[dict] = []
    original = ScheduleRepository.built_in_schedule_has_work

    async def _recording(self, title, org, *, builtin_key=None, schedule_id=None,
                         user_id=None):
        captured.append(
            {
                "title": title,
                "builtin_key": builtin_key,
                "schedule_id": schedule_id,
                "user_id": user_id,
            }
        )
        return await original(
            self,
            title,
            org,
            builtin_key=builtin_key,
            schedule_id=schedule_id,
            user_id=user_id,
        )

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _recording
    )

    calls = await _run_dispatcher(
        monkeypatch, [_pending_task(org_id, user_id, builtin_key)]
    )

    assert captured, "the predicate was never consulted"
    assert captured[0]["schedule_id"] == schedule_id
    assert captured[0]["user_id"] == user_id
    assert captured[0]["builtin_key"] == builtin_key
    # The seeded row has no work, so the window argument still yields a skip.
    assert calls["sessions"] == []


@pytest.mark.parametrize("builtin_key", BUILTIN_KEYS)
@pytest.mark.asyncio
async def test_dispatch_fails_closed_when_the_predicate_raises(
    db_pool, test_organization, test_user, builtin_key, monkeypatch
):
    """An unreadable predicate must skip, not guess — and never open a session."""
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    await _seed_builtin_schedule(db_pool, org_id, user_id, builtin_key)

    async def _explode(self, *_args, **_kwargs):
        raise RuntimeError("predicate unavailable")

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _explode
    )

    calls = await _run_dispatcher(
        monkeypatch, [_pending_task(org_id, user_id, builtin_key)]
    )

    assert calls["sessions"] == []
    gate_events = [e for e in calls["events"] if e[1] == "builtin_gate_skipped"]
    assert len(gate_events) == 1
    assert gate_events[0][2]["reason"] == "gate_error"
    assert "RuntimeError" in gate_events[0][2]["error"]
    assert await _ledger_counts(db_pool, org_id) == (0, 0)


# ── paths 3 and 4: the daemon's direct loops ───────────────────────────────


async def _run_cognitive_cycle(monkeypatch, org_id: str) -> list[dict]:
    daemon = LucentDaemon()
    daemon.instance_id = "instance-cognitive-regression"
    sessions: list[dict] = []

    async def _org():
        return org_id

    async def _reload(*_args, **_kwargs):
        return None

    async def _verify(_instance_id):
        return True

    async def _adapt():
        return None

    async def _prompt():
        return "system"

    async def _run_session(session_name, *args, **kwargs):
        sessions.append({"name": session_name, "args": args, "kwargs": kwargs})
        return "done"

    monkeypatch.setattr(daemon, "_get_daemon_org_id", _org)
    monkeypatch.setattr(daemon, "_reload_runtime_settings", _reload)
    monkeypatch.setattr(daemon, "_check_environment_adaptation", _adapt)
    monkeypatch.setattr(daemon, "run_session", _run_session)
    monkeypatch.setattr("daemon.daemon._verify_and_provision_key", _verify)
    monkeypatch.setattr("daemon.daemon.build_cognitive_prompt", _prompt)

    await daemon.run_cognitive_cycle()
    return sessions


async def _run_learning_extraction(monkeypatch, org_id: str) -> list[dict]:
    daemon = LucentDaemon()
    daemon.instance_id = "instance-autonomic-regression"
    sessions: list[dict] = []

    async def _org():
        return org_id

    async def _prompt(*_args, **_kwargs):
        return "system prompt"

    async def _run_session(session_name, *args, **kwargs):
        sessions.append({"name": session_name, "args": args, "kwargs": kwargs})
        return "done"

    monkeypatch.setattr(daemon, "_get_daemon_org_id", _org)
    monkeypatch.setattr(daemon, "run_session", _run_session)
    monkeypatch.setattr("daemon.daemon.build_subagent_prompt", _prompt)

    await daemon.run_learning_extraction()
    return sessions


@pytest.mark.asyncio
async def test_cognitive_loop_no_work_opens_no_session(
    db_pool, test_organization, test_user, monkeypatch
):
    org_id = str(test_organization["id"])
    await _seed_builtin_schedule(
        db_pool, org_id, str(test_user["id"]), COGNITIVE
    )

    sessions = await _run_cognitive_cycle(monkeypatch, org_id)

    assert sessions == []
    assert await _ledger_counts(db_pool, org_id) == (0, 0)


@pytest.mark.asyncio
async def test_autonomic_learning_loop_no_work_opens_no_session(
    db_pool, test_organization, test_user, monkeypatch
):
    org_id = str(test_organization["id"])
    await _seed_builtin_schedule(
        db_pool, org_id, str(test_user["id"]), LEARNING
    )

    sessions = await _run_learning_extraction(monkeypatch, org_id)

    assert sessions == []
    assert await _ledger_counts(db_pool, org_id) == (0, 0)


@pytest.mark.asyncio
async def test_cognitive_loop_real_work_opens_one_gated_session(
    db_pool, test_organization, test_user, monkeypatch
):
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    schedule_id = await _seed_builtin_schedule(db_pool, org_id, user_id, COGNITIVE)
    await _seed_candidate(db_pool, org_id, user_id, COGNITIVE)

    captured: list[str | None] = []
    original = ScheduleRepository.built_in_schedule_has_work

    async def _recording(self, *args, **kwargs):
        captured.append(kwargs.get("schedule_id"))
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _recording
    )

    sessions = await _run_cognitive_cycle(monkeypatch, org_id)

    assert len(sessions) == 1
    assert sessions[0]["name"].startswith("cognitive-")
    assert captured == [schedule_id]


@pytest.mark.asyncio
async def test_autonomic_loop_real_work_opens_one_gated_session(
    db_pool, test_organization, test_user, monkeypatch
):
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    schedule_id = await _seed_builtin_schedule(db_pool, org_id, user_id, LEARNING)
    await _seed_candidate(db_pool, org_id, user_id, LEARNING)

    captured: list[str | None] = []
    original = ScheduleRepository.built_in_schedule_has_work

    async def _recording(self, *args, **kwargs):
        captured.append(kwargs.get("schedule_id"))
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _recording
    )

    sessions = await _run_learning_extraction(monkeypatch, org_id)

    assert len(sessions) == 1
    assert sessions[0]["name"] == "autonomic-learning"
    assert captured == [schedule_id]


@pytest.mark.asyncio
async def test_org_gate_checks_each_rows_own_schedule_id(
    db_pool, test_organization, test_user, clean_test_data, monkeypatch
):
    """Both owners' rows are evaluated with their own windows, not one shared one."""
    org_id = str(test_organization["id"])
    owner_a = str(test_user["id"])
    owner_b = await _insert_member(db_pool, org_id, clean_test_data, "other")
    sid_a = await _seed_builtin_schedule(db_pool, org_id, owner_a, LEARNING)
    sid_b = await _seed_builtin_schedule(db_pool, org_id, owner_b, LEARNING)

    captured: list[str | None] = []

    async def _false(self, _title, _org, *, builtin_key=None, schedule_id=None,
                     user_id=None):
        captured.append(schedule_id)
        return False

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _false
    )

    sessions = await _run_learning_extraction(monkeypatch, org_id)

    assert sessions == []
    assert sorted(captured) == sorted([sid_a, sid_b])


@pytest.mark.asyncio
async def test_cognitive_loop_fails_closed_when_rows_cannot_be_read(
    db_pool, test_organization, test_user, monkeypatch
):
    org_id = str(test_organization["id"])
    await _seed_builtin_schedule(db_pool, org_id, str(test_user["id"]), COGNITIVE)

    async def _explode(self, *_args, **_kwargs):
        raise RuntimeError("repository unreadable")

    monkeypatch.setattr(
        ScheduleRepository, "find_built_in_schedules_for_org", _explode
    )

    sessions = await _run_cognitive_cycle(monkeypatch, org_id)

    assert sessions == []
    assert await _ledger_counts(db_pool, org_id) == (0, 0)


@pytest.mark.asyncio
async def test_autonomic_loop_fails_closed_when_rows_cannot_be_read(
    db_pool, test_organization, test_user, monkeypatch
):
    org_id = str(test_organization["id"])
    await _seed_builtin_schedule(db_pool, org_id, str(test_user["id"]), LEARNING)

    async def _explode(self, *_args, **_kwargs):
        raise RuntimeError("repository unreadable")

    monkeypatch.setattr(
        ScheduleRepository, "find_built_in_schedules_for_org", _explode
    )

    sessions = await _run_learning_extraction(monkeypatch, org_id)

    assert sessions == []
    assert await _ledger_counts(db_pool, org_id) == (0, 0)


# ── path 1: the schedule trigger ───────────────────────────────────────────


async def _trigger_workflow(db_pool, schedule_id: str, org_id: str, owner_id: str):
    from lucent.api.deps import CurrentUser
    from lucent.api.routers.schedules import _trigger_schedule_execution

    # The scheduler plane acts as a daemon principal and derives the effective
    # owner from the row — exactly how the due-schedule loop fires it.
    daemon_user = CurrentUser(
        id=UUID(owner_id),
        organization_id=UUID(org_id),
        role="daemon",
        email=None,
        display_name=None,
        auth_method="api_key",
        external_id="daemon-service:test",
    )
    return await _trigger_schedule_execution(
        schedule_id, daemon_user, pool=db_pool, force=True
    )


@pytest.mark.parametrize("builtin_key", BUILTIN_KEYS)
@pytest.mark.asyncio
async def test_trigger_does_not_materialize_another_owners_work(
    db_pool, test_organization, test_user, clean_test_data, builtin_key
):
    """One owner's eligible work must not wake another owner's schedule row.

    This is the cross-user amplification the org-wide predicate caused: a
    single tagged memory or goal satisfied every per-user row in the org.
    """
    org_id = str(test_organization["id"])
    owner_with_work = str(test_user["id"])
    owner_without_work = await _insert_member(
        db_pool, org_id, clean_test_data, "nowork"
    )
    await _insert_agent(db_pool, org_id, owner_without_work, "code")
    schedule_id = await _seed_builtin_schedule(
        db_pool, org_id, owner_without_work, builtin_key
    )
    # Work belongs only to the other owner.
    await _seed_candidate(db_pool, org_id, owner_with_work, builtin_key)

    result = await _trigger_workflow(db_pool, schedule_id, org_id, owner_without_work)

    assert result.get("skipped") is True
    assert result["event"]["reason"] == "no_eligible_work"
    assert await _request_task_counts(db_pool, org_id) == (0, 0)


@pytest.mark.parametrize("builtin_key", BUILTIN_KEYS)
@pytest.mark.asyncio
async def test_trigger_fails_closed_when_predicate_raises(
    db_pool, test_organization, test_user, monkeypatch, builtin_key
):
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    schedule_id = await _seed_builtin_schedule(db_pool, org_id, user_id, builtin_key)

    async def _explode(self, *_args, **_kwargs):
        raise RuntimeError("predicate unavailable")

    monkeypatch.setattr(
        ScheduleRepository, "built_in_schedule_has_work", _explode
    )

    result = await _trigger_workflow(db_pool, schedule_id, org_id, user_id)

    assert result.get("skipped") is True
    assert result["event"]["reason"] == "gate_error"
    assert "RuntimeError" in result["event"]["error"]
    assert await _request_task_counts(db_pool, org_id) == (0, 0)


# ── requirement 3, at the predicate itself: the since window ──────────────


@pytest.mark.asyncio
async def test_learning_extraction_window_narrows_to_the_rows_last_run(
    db_pool, test_organization, test_user, clean_test_data
):
    """A memory inside the flat 7-day window but outside the row's own window.

    Three calls pin the distinction:
      * ``schedule_id=<row with a recent completed run>`` -> False (narrowed);
      * ``schedule_id=None`` -> True (the widened window that makes a missing id
        look like a working gate);
      * ``schedule_id=<row with an older completed run>`` -> True (the work is
        genuinely eligible for a row that has not run since).
    """
    org_id = str(test_organization["id"])
    owner_a = str(test_user["id"])
    owner_b = await _insert_member(db_pool, org_id, clean_test_data, "window")
    now = datetime.now(timezone.utc)

    schedule_a = await _seed_builtin_schedule(db_pool, org_id, owner_a, LEARNING)
    schedule_b = await _seed_builtin_schedule(db_pool, org_id, owner_b, LEARNING)
    # Each owner has a candidate two hours old.
    await _seed_candidate(
        db_pool, org_id, owner_a, LEARNING, updated_at=now - timedelta(hours=2)
    )
    await _seed_candidate(
        db_pool, org_id, owner_b, LEARNING, updated_at=now - timedelta(hours=2)
    )
    # A already completed a run one hour ago: the candidate predates it.
    await _insert_completed_run(db_pool, schedule_a, now - timedelta(hours=1))
    # B last ran three hours ago: the candidate is inside B's window.
    await _insert_completed_run(db_pool, schedule_b, now - timedelta(hours=3))

    repo = ScheduleRepository(db_pool)

    assert (
        await repo.learning_extraction_has_work(
            org_id, schedule_id=schedule_a, user_id=owner_a
        )
        is False
    )
    assert (
        await repo.learning_extraction_has_work(
            org_id, schedule_id=None, user_id=owner_a
        )
        is True
    )
    # B last ran three hours ago, so B's own two-hour-old candidate is inside
    # B's own window — the id admits as well as narrows.
    assert (
        await repo.learning_extraction_has_work(
            org_id, schedule_id=schedule_b, user_id=owner_b
        )
        is True
    )
