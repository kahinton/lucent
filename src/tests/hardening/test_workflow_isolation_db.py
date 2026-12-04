"""Adversarial, real-database isolation tests for per-user workflows.

Migration 177 gives every workflow (``schedules`` row) exactly one user owner,
and the ``ScheduleRepository`` user plane is owner-scoped by construction.
These tests prove the security properties against a **real Postgres**:

* user B cannot list, get, update, toggle, delete or trigger user A's workflow;
* a workflow belonging to another organization is invisible;
* due-workflow discovery returns each user's own rows, and the daemon fan-out
  (``get_due_schedules_for_org_system`` + ``mark_schedule_run``) fires each
  user's due workflow exactly once;
* a user with no workflows receives an empty set rather than another user's;
* a workflow query with no user scope fails closed.

They run only against a database explicitly named for testing via
``LUCENT_SCHEDULES_TEST_DATABASE_URL``. They deliberately never read
``DATABASE_URL`` / ``DAEMON_DATABASE_URL``. With no test DSN, or if migration
177 is not applied, the module skips.

Every row lives under a fresh random organization and is deleted in teardown.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager

import pytest

TEST_DSN_ENV = "LUCENT_SCHEDULES_TEST_DATABASE_URL"


@pytest.fixture
def dsn() -> str:
    url = os.environ.get(TEST_DSN_ENV)
    if not url:
        pytest.skip(
            f"{TEST_DSN_ENV} not set; refusing to fall back to the live database"
        )
    return url


@pytest.fixture
async def pool(dsn):
    asyncpg = pytest.importorskip("asyncpg")
    from lucent.db.pool import _init_connection

    created = await asyncpg.create_pool(
        dsn=dsn, min_size=1, max_size=4, init=_init_connection
    )
    try:
        has_user_id = await created.fetchval(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'schedules' AND column_name = 'user_id'"
        )
        if not has_user_id:
            pytest.skip(
                "migration 177 (schedules.user_id) is not applied to the test "
                "database; refusing to assert the per-user model against an "
                "unmigrated schema"
            )
        yield created
    finally:
        await created.close()


@pytest.fixture
async def repo_pool(pool, monkeypatch):
    """Route the repository's process-pool acquire onto the isolated test pool."""
    import lucent.db.schedules as sched_mod
    from lucent.db.pool import scoped_acquire_on

    @asynccontextmanager
    async def _acquire(user_id=None, organization_id=None, role=None):
        async with scoped_acquire_on(
            pool,
            user_id=user_id,
            organization_id=organization_id,
            role=role,
        ) as conn:
            yield conn

    monkeypatch.setattr(sched_mod, "scoped_acquire", _acquire)
    return pool


@pytest.fixture(autouse=True)
def _no_ambient_user():
    from lucent.auth import set_current_user

    set_current_user(None)
    yield
    set_current_user(None)


async def _add_org(pool, label: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO organizations (id, name) VALUES ($1, $2)",
        org_id,
        f"{label}-{org_id}",
    )
    return org_id


async def _add_user(pool, org_id: uuid.UUID, *, role: str = "member") -> uuid.UUID:
    user_id = uuid.uuid4()
    await pool.execute(
        """INSERT INTO users
               (id, organization_id, external_id, provider, email, display_name, role)
           VALUES ($1, $2, $3, 'local', $4, $5, $6)""",
        user_id,
        org_id,
        f"test-{user_id}",
        f"{user_id}@example.test",
        f"test-{user_id}",
        role,
    )
    return user_id


@pytest.fixture
async def world(repo_pool):
    """Two orgs, two users (A, B) plus a no-workflow user in org1, one user in org2."""
    from lucent.db.schedules import ScheduleRepository

    pool = repo_pool
    org1 = await _add_org(pool, "wf-isolation-1")
    org2 = await _add_org(pool, "wf-isolation-2")
    user_a = await _add_user(pool, org1)
    user_b = await _add_user(pool, org1)
    user_none = await _add_user(pool, org1)
    user_c = await _add_user(pool, org2)

    repo = ScheduleRepository(pool)

    async def _mk(title: str, org: uuid.UUID, owner: uuid.UUID) -> uuid.UUID:
        row = await repo.create_schedule(
            title,
            str(org),
            schedule_type="interval",
            interval_seconds=3600,
            user_id=str(owner),
        )
        return uuid.UUID(str(row["id"]))

    a_wf = await _mk("A workflow", org1, user_a)
    b_wf = await _mk("B workflow", org1, user_b)
    c_wf = await _mk("C workflow", org2, user_c)

    try:
        yield {
            "pool": pool,
            "repo": repo,
            "org1": org1,
            "org2": org2,
            "a": user_a,
            "b": user_b,
            "none": user_none,
            "c": user_c,
            "a_wf": a_wf,
            "b_wf": b_wf,
            "c_wf": c_wf,
        }
    finally:
        # schedules purge their auth_ids/clearances via the migration-122/123
        # triggers; schedule_runs cascade. Users then orgs.
        await pool.execute(
            "DELETE FROM schedules WHERE organization_id = ANY($1::uuid[])",
            [org1, org2],
        )
        await pool.execute(
            "DELETE FROM users WHERE organization_id = ANY($1::uuid[])",
            [org1, org2],
        )
        await pool.execute(
            "DELETE FROM organizations WHERE id = ANY($1::uuid[])",
            [org1, org2],
        )


def _ids(result: dict) -> set[str]:
    return {str(item["id"]) for item in result["items"]}


# ═════════════════════════════════════════════════════════════════════
# Cross-user: B can neither read nor mutate A's workflow
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_b_cannot_get_a_workflow(world):
    repo, org1 = world["repo"], world["org1"]
    assert await repo.get_schedule(str(world["a_wf"]), str(org1), user_id=str(world["a"]))
    assert (
        await repo.get_schedule(str(world["a_wf"]), str(org1), user_id=str(world["b"]))
        is None
    )


@pytest.mark.asyncio
async def test_b_cannot_list_a_workflow(world):
    repo, org1 = world["repo"], world["org1"]
    b_result = await repo.list_schedules(str(org1), user_id=str(world["b"]))
    assert _ids(b_result) == {str(world["b_wf"])}
    a_result = await repo.list_schedules(str(org1), user_id=str(world["a"]))
    assert _ids(a_result) == {str(world["a_wf"])}
    assert a_result["total_count"] == 1 and b_result["total_count"] == 1


@pytest.mark.asyncio
async def test_b_cannot_edit_toggle_or_delete_a_workflow(world):
    repo, org1, pool = world["repo"], world["org1"], world["pool"]
    a_id, b_id = str(world["a_wf"]), str(world["b"])

    assert (
        await repo.update_schedule(a_id, str(org1), user_id=b_id, title="hijacked")
        is None
    )
    assert (
        await repo.toggle_schedule(a_id, str(org1), False, user_id=b_id) is None
    )
    assert await repo.delete_schedule(a_id, str(org1), user_id=b_id) is False

    title = await pool.fetchval("SELECT title FROM schedules WHERE id = $1", a_id)
    assert title == "A workflow"
    still = await repo.get_schedule(a_id, str(org1), user_id=str(world["a"]))
    assert still is not None and still["enabled"] is True


@pytest.mark.asyncio
async def test_b_cannot_trigger_a_workflow(world):
    repo, org1 = world["repo"], world["org1"]
    # A trigger begins by locking the owner's row; B's predicate matches nothing
    # and the repository refuses to fire a workflow it cannot see.
    with pytest.raises(ValueError):
        await repo.mark_schedule_run(
            str(world["a_wf"]), org_id=str(org1), user_id=str(world["b"])
        )
    # The owner can lock and fire it.
    run = await repo.mark_schedule_run(
        str(world["a_wf"]), org_id=str(org1), user_id=str(world["a"]), force=True
    )
    assert run is not None


@pytest.mark.asyncio
async def test_b_cannot_read_a_run_history(world):
    repo, org1 = world["repo"], world["org1"]
    await repo.mark_schedule_run(
        str(world["a_wf"]), org_id=str(org1), user_id=str(world["a"]), force=True
    )
    a_runs = await repo.list_runs(str(world["a_wf"]), org_id=str(org1), user_id=str(world["a"]))
    assert a_runs["total_count"] >= 1
    b_runs = await repo.list_runs(str(world["a_wf"]), org_id=str(org1), user_id=str(world["b"]))
    assert b_runs["total_count"] == 0 and b_runs["items"] == []


# ═════════════════════════════════════════════════════════════════════
# Cross-org: invisible
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_cross_org_workflow_invisible(world):
    repo = world["repo"]
    assert (
        await repo.get_schedule(str(world["a_wf"]), str(world["org2"]), user_id=str(world["c"]))
        is None
    )
    # Same owner id, wrong org: still invisible.
    assert (
        await repo.get_schedule(str(world["c_wf"]), str(world["org1"]), user_id=str(world["c"]))
        is None
    )
    c_list = await repo.list_schedules(str(world["org2"]), user_id=str(world["c"]))
    assert _ids(c_list) == {str(world["c_wf"])}


# ═════════════════════════════════════════════════════════════════════
# A user with no workflows inherits nothing
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_user_with_no_workflows_gets_none(world):
    repo, org1 = world["repo"], world["org1"]
    empty = str(world["none"])
    listed = await repo.list_schedules(str(org1), user_id=empty)
    assert listed["items"] == [] and listed["total_count"] == 0
    summary = await repo.get_summary(str(org1), user_id=empty)
    assert int(summary["total"]) == 0
    due = await repo.get_due_schedules(str(org1), user_id=empty)
    assert due == []


@pytest.mark.asyncio
async def test_summary_counts_only_owner(world):
    repo, org1 = world["repo"], world["org1"]
    a_summary = await repo.get_summary(str(org1), user_id=str(world["a"]))
    b_summary = await repo.get_summary(str(org1), user_id=str(world["b"]))
    assert int(a_summary["total"]) == 1
    assert int(b_summary["total"]) == 1


# ═════════════════════════════════════════════════════════════════════
# Due discovery + daemon fan-out: each user's workflow exactly once
# ═════════════════════════════════════════════════════════════════════


async def _make_due(pool, *schedule_ids: uuid.UUID) -> None:
    for schedule_id in schedule_ids:
        await pool.execute(
            """UPDATE schedules
               SET next_run_at = now() - interval '1 minute',
                   enabled = true, status = 'active', trigger_type = 'schedule'
               WHERE id = $1""",
            schedule_id,
        )


@pytest.mark.asyncio
async def test_due_discovery_is_per_user(world):
    repo, org1, pool = world["repo"], world["org1"], world["pool"]
    await _make_due(pool, world["a_wf"], world["b_wf"])

    a_due = await repo.get_due_schedules(str(org1), user_id=str(world["a"]))
    b_due = await repo.get_due_schedules(str(org1), user_id=str(world["b"]))
    assert {str(r["id"]) for r in a_due} == {str(world["a_wf"])}
    assert {str(r["id"]) for r in b_due} == {str(world["b_wf"])}


@pytest.mark.asyncio
async def test_system_fanout_enumerates_each_row_once(world):
    repo, org1, pool = world["repo"], world["org1"], world["pool"]
    await _make_due(pool, world["a_wf"], world["b_wf"])

    rows = await repo.get_due_schedules_for_org_system(str(org1))
    ids = [str(r["id"]) for r in rows]
    assert sorted(ids) == sorted([str(world["a_wf"]), str(world["b_wf"])])
    assert len(ids) == len(set(ids)), "a due workflow must not be enumerated twice"
    # Each row carries the owner the trigger must act as.
    by_id = {str(r["id"]): r for r in rows}
    assert str(by_id[str(world["a_wf"])]["user_id"]) == str(world["a"])
    assert str(by_id[str(world["b_wf"])]["user_id"]) == str(world["b"])


@pytest.mark.asyncio
async def test_fanout_triggers_each_workflow_exactly_once(world):
    repo, org1, pool = world["repo"], world["org1"], world["pool"]
    await _make_due(pool, world["a_wf"], world["b_wf"])

    rows = await repo.get_due_schedules_for_org_system(str(org1))
    runs = []
    for row in rows:
        run = await repo.mark_schedule_run(
            str(row["id"]), org_id=str(org1), user_id=str(row["user_id"])
        )
        assert run is not None
        runs.append(run)
        # A second pass over the same fan-out must not fire it again.
        again = await repo.mark_schedule_run(
            str(row["id"]), org_id=str(org1), user_id=str(row["user_id"])
        )
        assert again is None
    assert len(runs) == 2

    # Exactly one run per workflow.
    for schedule_id in (str(world["a_wf"]), str(world["b_wf"])):
        count = await pool.fetchval(
            "SELECT count(*) FROM schedule_runs WHERE schedule_id = $1",
            uuid.UUID(schedule_id),
        )
        assert count == 1


@pytest.mark.asyncio
async def test_two_concurrent_pollers_fire_a_due_workflow_once(world):
    """Two schedulers polling the same due row must fire it exactly once.

    ``mark_schedule_run`` takes ``FOR UPDATE`` on the owner's row inside a
    transaction and re-checks ``next_run_at`` under that lock. Run the two
    claims concurrently through separate pool connections (max_size=4) so the
    second one genuinely blocks on the first rather than observing a settled
    state — this is the daemon-restart/double-poller race, not a sequential
    repeat.
    """
    repo, org1, pool = world["repo"], world["org1"], world["pool"]
    await _make_due(pool, world["a_wf"])

    async def _poll() -> dict | None:
        return await repo.mark_schedule_run(
            str(world["a_wf"]), org_id=str(org1), user_id=str(world["a"])
        )

    results = await asyncio.gather(_poll(), _poll())
    fired = [run for run in results if run is not None]
    assert len(fired) == 1, f"expected exactly one winner, got {len(fired)}"
    assert results.count(None) == 1

    count = await pool.fetchval(
        "SELECT count(*) FROM schedule_runs WHERE schedule_id = $1",
        world["a_wf"],
    )
    assert count == 1, "two pollers must not create two runs"
    # The loser must not have advanced the owner's run_count twice.
    run_count = await pool.fetchval(
        "SELECT run_count FROM schedules WHERE id = $1", world["a_wf"]
    )
    assert run_count == 1


# ═════════════════════════════════════════════════════════════════════
# Fail-closed: no scope ⇒ refuse, never widen
# ═════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_missing_user_scope_fails_closed(world):
    from lucent.db.schedules import WorkflowScopeError

    repo, org1 = world["repo"], world["org1"]
    for call in (
        lambda: repo.get_schedule(str(world["a_wf"]), str(org1)),
        lambda: repo.list_schedules(str(org1)),
        lambda: repo.get_summary(str(org1)),
        lambda: repo.get_due_schedules(str(org1)),
    ):
        with pytest.raises(WorkflowScopeError):
            await call()
