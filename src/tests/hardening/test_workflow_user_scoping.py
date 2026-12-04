"""Regression tests: workflow repository is owner-scoped by construction.

Migration 177 gives every workflow (``schedules`` row) exactly one user owner
and the repository refuses to run a workflow query without a user scope. These
tests prove that contract at the unit level, without a database:

* every user-plane query carries an ``organization_id`` **and** ``user_id``
  predicate, and the owner parameter is the caller's user — not the org;
* a call with no explicit ``user_id`` and no request-scoped principal raises
  :class:`WorkflowScopeError` instead of widening to the organization;
* the run lifecycle (trigger / complete / fail / link) and run history are
  joined back to the owning schedule, so a correct ``run_id`` for another
  user's workflow still matches nothing.

``scoped_acquire`` resolves the process pool internally, so the tests replace
it with a recording connection. This is deterministic and needs no Postgres;
the isolated-database schema/constraint tests live in
``test_builtin_workflows_per_user_schema.py`` and are skipped unless an
explicit *test* DSN is provided (never the live database).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import lucent.db.schedules as sched_mod
from lucent.auth import set_current_user
from lucent.db.schedules import ScheduleRepository, WorkflowScopeError

ORG = "0f9abaa4-7489-47ab-8d6c-7c5be8d69d51"
USER_A = "7b2129ec-392c-4787-85b7-184ae8c23ed4"
USER_B = "11111111-2222-3333-4444-555555555555"
SCHED = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
RUN = "99999999-8888-7777-6666-555555555555"


class RecordingConn:
    """Minimal asyncpg connection that records SQL and replays canned rows."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.executed: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def _record(self, kind: str, query: str, params: tuple) -> None:
        self.executed.append(
            {"kind": kind, "query": " ".join(str(query).split()), "params": params}
        )

    async def fetchrow(self, query: str, *params: Any) -> Any:
        self._record("fetchrow", query, params)
        return self._responses.pop(0) if self._responses else None

    async def fetch(self, query: str, *params: Any) -> list[Any]:
        self._record("fetch", query, params)
        return self._responses.pop(0) if self._responses else []

    async def fetchval(self, query: str, *params: Any) -> Any:
        self._record("fetchval", query, params)
        return self._responses.pop(0) if self._responses else None

    async def execute(self, query: str, *params: Any) -> str:
        self._record("execute", query, params)
        return "DELETE 1"

    @asynccontextmanager
    async def transaction(self):
        yield self

    def query_for(self, kind: str) -> str:
        return next(e["query"] for e in self.executed if e["kind"] == kind)


@pytest.fixture(autouse=True)
def _no_ambient_user():
    """Guarantee no request-scoped principal leaks in from another test."""
    set_current_user(None)
    yield
    set_current_user(None)


@pytest.fixture
def conn(monkeypatch):
    """Patch ``scoped_acquire`` to yield a recording connection.

    Returns a factory so a test can supply the rows the statements replay and
    can also inspect the scope the repository asked for.
    """
    scopes: list[dict[str, Any]] = []

    def _install(responses: list[Any] | None = None) -> RecordingConn:
        recording = RecordingConn(responses)

        @asynccontextmanager
        async def _fake_scoped_acquire(**kwargs):
            scopes.append(kwargs)
            yield recording

        monkeypatch.setattr(sched_mod, "scoped_acquire", _fake_scoped_acquire)
        recording.scopes = scopes  # type: ignore[attr-defined]
        return recording

    return _install


def _repo() -> ScheduleRepository:
    return ScheduleRepository(pool=object())  # pool unused under the fake


# ═════════════════════════════════════════════════════════════════════
# Fail-closed: no user scope ⇒ raise, never widen
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "call",
    [
        lambda r: r.get_schedule(SCHED, ORG),
        lambda r: r.list_schedules(ORG),
        lambda r: r.get_summary(ORG),
        lambda r: r.list_runs(SCHED, org_id=ORG),
        lambda r: r.update_schedule(SCHED, ORG, title="x"),
        lambda r: r.delete_schedule(SCHED, ORG),
        lambda r: r.mark_schedule_run(SCHED, org_id=ORG),
        lambda r: r.complete_run(RUN, org_id=ORG),
        lambda r: r.fail_run(RUN, org_id=ORG),
        lambda r: r.link_run_to_request(RUN, "req", org_id=ORG),
        lambda r: r.get_due_schedules(ORG),
        lambda r: r.get_latest_run(org_id=ORG, schedule_run_id=RUN),
    ],
)
@pytest.mark.asyncio
async def test_missing_user_scope_raises(conn, call):
    conn([])
    with pytest.raises(WorkflowScopeError):
        await call(_repo())


# ═════════════════════════════════════════════════════════════════════
# Every user-plane query is scoped by org AND user
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_get_schedule_scoped(conn):
    recording = conn([None])
    await _repo().get_schedule(SCHED, ORG, user_id=USER_A)
    sql = recording.query_for("fetchrow")
    assert "organization_id = $2" in sql
    assert "user_id = $3" in sql
    assert recording.executed[0]["params"][:3] == (SCHED, ORG, USER_A)
    # The scope handed to scoped_acquire is the owner, not the org alone.
    assert recording.scopes[0]["user_id"] == USER_A


@pytest.mark.asyncio
async def test_list_schedules_scoped(conn):
    recording = conn([{"total": 0}, []])
    await _repo().list_schedules(ORG, user_id=USER_A)
    assert "organization_id = $1" in recording.query_for("fetchrow")
    assert "user_id = $2" in recording.query_for("fetchrow")
    assert recording.executed[0]["params"][:2] == (ORG, USER_A)


@pytest.mark.asyncio
async def test_update_and_delete_scoped(conn):
    recording = conn([None])
    await _repo().update_schedule(SCHED, ORG, user_id=USER_A, title="new")
    sql = recording.query_for("fetchrow")
    assert "organization_id = $" in sql and "user_id = $" in sql
    assert recording.executed[0]["params"][-3:] == (SCHED, ORG, USER_A)

    recording = conn([None])
    await _repo().delete_schedule(SCHED, ORG, user_id=USER_A)
    delete_sql = recording.query_for("execute")
    assert "user_id = $3" in delete_sql
    assert recording.executed[-1]["params"] == (SCHED, ORG, USER_A)


@pytest.mark.asyncio
async def test_create_schedule_records_owner(conn):
    recording = conn([{"id": SCHED}])
    await _repo().create_schedule(
        "My workflow", ORG, user_id=USER_A, schedule_type="manual", created_by=None
    )
    sql = recording.query_for("fetchrow")
    assert "user_id" in sql.split("VALUES")[0]
    # owner is the final INSERT parameter and created_by defaulted to it.
    params = recording.executed[0]["params"]
    assert params[-1] == USER_A
    assert params.count(USER_A) >= 2  # user_id + created_by default


@pytest.mark.asyncio
async def test_mark_schedule_run_scoped(conn):
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    schedule_row = {
        "id": SCHED,
        "status": "active",
        "next_run_at": past,
        "run_count": 0,
        "schedule_type": "interval",
        "interval_seconds": 60,
        "cron_expression": None,
        "timezone": "UTC",
        "max_runs": None,
        "expires_at": None,
    }
    recording = conn([schedule_row, {"id": RUN}])
    await _repo().mark_schedule_run(SCHED, org_id=ORG, user_id=USER_A)
    select_sql = recording.executed[0]["query"]
    assert "user_id = $2" in select_sql and "FOR UPDATE" in select_sql
    assert recording.executed[0]["params"] == (SCHED, USER_A)
    update_sql = recording.query_for("execute")
    assert "user_id = $6" in update_sql
    assert recording.executed[-1]["params"][-1] == USER_A


@pytest.mark.asyncio
async def test_run_lifecycle_joined_to_owner(conn):
    for method, kind in (
        ("complete_run", "fetchrow"),
        ("fail_run", "fetchrow"),
    ):
        recording = conn([None])
        await getattr(_repo(), method)(RUN, org_id=ORG, user_id=USER_A)
        sql = recording.query_for(kind)
        assert "FROM schedules s" in sql
        assert "s.user_id = $3" in sql
        # (run_id, result/error, owner) — the owner is always the last param.
        assert recording.executed[0]["params"] == (RUN, None, USER_A)

    recording = conn([None])
    await _repo().link_run_to_request(RUN, "req", org_id=ORG, user_id=USER_A)
    sql = recording.query_for("execute")
    assert "s.user_id = $3" in sql
    assert recording.executed[0]["params"][-1] == USER_A


@pytest.mark.asyncio
async def test_list_runs_joined_to_owner(conn):
    recording = conn([{"total": 0}, []])
    await _repo().list_runs(SCHED, org_id=ORG, user_id=USER_A)
    count_sql = recording.query_for("fetchrow")
    assert "JOIN schedules s" in count_sql
    assert "s.user_id = $2" in count_sql
    assert recording.executed[0]["params"][:3] == (SCHED, USER_A, ORG)


@pytest.mark.asyncio
async def test_get_summary_scoped(conn):
    recording = conn([{"total": 0}])
    await _repo().get_summary(ORG, user_id=USER_A)
    sql = recording.query_for("fetchrow")
    assert "organization_id = $1" in sql
    assert "user_id = $2" in sql
    assert recording.executed[0]["params"][:2] == (ORG, USER_A)


# ═════════════════════════════════════════════════════════════════════
# Cross-user is impossible: a mismatched owner matches nothing
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_other_users_row_reads_as_absent(conn):
    """The DB returns no row for a non-owner; the repository must not invent one."""
    recording = conn([None])  # user B's predicate matches nothing
    assert await _repo().get_schedule(SCHED, ORG, user_id=USER_B) is None
    assert recording.executed[0]["params"][2] == USER_B
    # And the trigger path raises "not found" rather than firing.
    recording = conn([None])
    with pytest.raises(ValueError):
        await _repo().mark_schedule_run(SCHED, org_id=ORG, user_id=USER_B)


@pytest.mark.asyncio
async def test_explicit_user_beats_ambient(conn):
    """An explicit owner is used verbatim even when a different principal is set."""
    set_current_user({"id": USER_A, "organization_id": ORG, "role": "member"})
    recording = conn([None])
    await _repo().get_schedule(SCHED, ORG, user_id=USER_B)
    assert recording.executed[0]["params"][2] == USER_B


@pytest.mark.asyncio
async def test_ambient_user_used_when_not_explicit(conn):
    """An authenticated request supplies the scope with no call-site change."""
    set_current_user({"id": USER_A, "organization_id": ORG, "role": "member"})
    recording = conn([None])
    await _repo().get_schedule(SCHED, ORG)
    assert recording.executed[0]["params"][2] == USER_A
