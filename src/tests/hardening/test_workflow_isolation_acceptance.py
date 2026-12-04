"""Adversarial, real-database acceptance tests for per-user workflow isolation.

These are the rollout gate for the per-user built-in workflow migration
(migration 177 + ``lucent.builtin_workflows``). Each test is a *named
acceptance case* that actively tries to break the ownership boundary and must
fail to break it. They do not assert that the code "looks scoped" — they run
the real repository, the real API choke point and the real seeding service
against a **real PostgreSQL database**, then check the database state.

Every test runs only against a database explicitly named for testing via
``LUCENT_SCHEDULES_TEST_DATABASE_URL``. The module refuses to fall back to, and
refuses to run against, ``DATABASE_URL``/``DAEMON_DATABASE_URL``: the live
database is never a fallback. With no test DSN the module skips rather than
silently passing.

Each test is isolated: a fresh organization per test, rows deleted in teardown,
one scratch database shared by the suite.

Acceptance cases
----------------
1. User B lists workflows and sees only their own built-ins, count exact.
2. User B fetches A's workflow id by direct id: not-found, byte-identical to a
   random UUID, while A's own fetch is a 200 control.
3. User B updates / disables / deletes / triggers A's workflow: no rows
   affected and A's full row snapshot is byte-identical before and after.
4. Cross-organization attempt: identical not-found, row untouched.
5. Malformed and non-UUID ids: identical not-found, no error leak, no 500.
6. Daemon path: A's workflow is never triggered under B's identity, and a due
   workflow fires exactly once when two daemon pollers run concurrently.
7. No NULL-user / wildcard escape hatch: a missing user scope raises, and the
   system-plane due enumeration skips ownerless rows instead of returning them.
8. Seeding cannot create a second copy for the same user, even under a forced
   duplicate insert that bypasses the seeder's ON CONFLICT guard.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager

import pytest

TEST_DSN_ENV = "LUCENT_SCHEDULES_TEST_DATABASE_URL"

# A test DSN must never be the live database, whatever it is called.
LIVE_DSN_ENVS = (
    "DATABASE_URL",
    "DAEMON_DATABASE_URL",
    "LUCENT_DATABASE_URL",
)

MALFORMED_IDS = (
    "not-a-uuid",
    "123",
    "",
    "%00",
    "00000000-0000-0000-0000-0000000000000",  # one char too long
    "'; DROP TABLE schedules; --",
)


# ── Fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture
def dsn() -> str:
    url = os.environ.get(TEST_DSN_ENV)
    if not url or not url.strip():
        pytest.skip(
            f"{TEST_DSN_ENV} not set; refusing to fall back to the live database"
        )
    for live_env in LIVE_DSN_ENVS:
        live = os.environ.get(live_env)
        if live and live.strip() == url.strip():
            pytest.fail(
                f"{TEST_DSN_ENV} is identical to {live_env}: refusing to run "
                "adversarial isolation tests against the live database. Point "
                "it at a disposable test database."
            )
    return url


@pytest.fixture
async def pool(dsn):
    asyncpg = pytest.importorskip("asyncpg")
    from lucent.db.pool import _init_connection

    created = await asyncpg.create_pool(
        dsn=dsn, min_size=1, max_size=6, init=_init_connection
    )
    try:
        has_owner = await created.fetchval(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'schedules' AND column_name = 'user_id'"
        )
        has_key = await created.fetchval(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'schedules' AND column_name = 'builtin_key'"
        )
        if not (has_owner and has_key):
            pytest.skip(
                "migration 177 (schedules.user_id / schedules.builtin_key) is "
                "not applied to the test database; refusing to assert the "
                "per-user model against an unmigrated schema"
            )
        yield created
    finally:
        await created.close()


@pytest.fixture
async def repo_pool(pool, monkeypatch):
    """Bind the repository's process ``scoped_acquire`` to the isolated pool."""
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
    """Every test starts with no request-scoped principal."""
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


def _ids(result: dict) -> set[str]:
    return {str(item["id"]) for item in result["items"]}


def _snapshot(value: dict) -> str:
    """Canonical, comparable serialization of a full row."""
    return json.dumps(value, sort_keys=True, default=str)


def _current_user(user_id: uuid.UUID, org_id: uuid.UUID, *, role: str = "owner"):
    from lucent.api.deps import CurrentUser

    return CurrentUser(
        id=user_id,
        organization_id=org_id,
        role=role,
        email=None,
        display_name=None,
    )


async def _api_get(pool, schedule_id: str, user) -> tuple[int, object]:
    """Invoke the real API GET handler and capture its response as a tuple."""
    from fastapi import HTTPException

    from lucent.api.routers.schedules import get_schedule as api_get_schedule

    try:
        body = await api_get_schedule(schedule_id, user, pool=pool)
        return 200, body
    except HTTPException as exc:
        return exc.status_code, exc.detail


@pytest.fixture
async def world(repo_pool):
    """Two orgs; A/B/no-workflow users in org1, C in org2, everyone seeded.

    A and B each own their own copy of every built-in; C owns theirs in org2.
    A additionally owns one hand-made (non-built-in) workflow used as the
    mutation target so deletion is exercised on a deletable row.
    """
    from lucent.builtin_workflows import (
        BUILTIN_WORKFLOW_KEYS,
        ensure_builtin_workflows,
    )
    from lucent.db.schedules import ScheduleRepository

    pool = repo_pool
    org1 = await _add_org(pool, "wf-accept-1")
    org2 = await _add_org(pool, "wf-accept-2")
    user_a = await _add_user(pool, org1)
    user_b = await _add_user(pool, org1)
    user_none = await _add_user(pool, org1)
    user_c = await _add_user(pool, org2)

    for user_id, org_id in ((user_a, org1), (user_b, org1), (user_c, org2)):
        await ensure_builtin_workflows(org_id, user_id, pool=pool)

    repo = ScheduleRepository(pool)
    a_custom = uuid.UUID(
        str(
            (
                await repo.create_schedule(
                    "A hand-made workflow",
                    str(org1),
                    schedule_type="interval",
                    interval_seconds=3600,
                    user_id=str(user_a),
                )
            )["id"]
        )
    )

    async def _builtin_ids(org_id: uuid.UUID, user_id: uuid.UUID) -> list[uuid.UUID]:
        rows = await pool.fetch(
            "SELECT id FROM schedules WHERE organization_id = $1::uuid "
            "AND user_id = $2::uuid AND is_system = true ORDER BY builtin_key",
            org_id,
            user_id,
        )
        return [uuid.UUID(str(r["id"])) for r in rows]

    a_builtins = await _builtin_ids(org1, user_a)
    b_builtins = await _builtin_ids(org1, user_b)
    c_builtins = await _builtin_ids(org2, user_c)
    assert len(a_builtins) == len(BUILTIN_WORKFLOW_KEYS)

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
            "a_custom": a_custom,
            "a_builtins": a_builtins,
            "b_builtins": b_builtins,
            "c_builtins": c_builtins,
            "a_builtin": a_builtins[0],
            "b_builtin": b_builtins[0],
            "builtin_count": len(BUILTIN_WORKFLOW_KEYS),
        }
    finally:
        orgs = [org1, org2]
        # 122's AFTER DELETE trigger purges each row's auth_id/clearances.
        await pool.execute(
            "DELETE FROM schedules WHERE organization_id = ANY($1::uuid[])", orgs
        )
        await pool.execute(
            "DELETE FROM users WHERE organization_id = ANY($1::uuid[])", orgs
        )
        await pool.execute(
            "DELETE FROM organizations WHERE id = ANY($1::uuid[])", orgs
        )


# ═════════════════════════════════════════════════════════════════════════
# Case 1 — listing shows only the caller's own built-ins, exact count
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_1_list_returns_only_own_builtins_exact_count(world):
    repo, org1 = world["repo"], world["org1"]

    b_list = await repo.list_schedules(str(org1), user_id=str(world["b"]))
    assert b_list["total_count"] == world["builtin_count"], (
        "B must see exactly their own built-in count, no more and no fewer"
    )
    assert len(b_list["items"]) == world["builtin_count"]
    assert _ids(b_list) == {str(i) for i in world["b_builtins"]}
    assert all(str(item["user_id"]) == str(world["b"]) for item in b_list["items"])

    # A sees their own copy plus the hand-made workflow; disjoint from B's ids.
    a_list = await repo.list_schedules(str(org1), user_id=str(world["a"]))
    assert _ids(a_list) == {
        str(world["a_custom"]),
        *{str(i) for i in world["a_builtins"]},
    }
    assert _ids(a_list).isdisjoint(_ids(b_list))

    # A user with no workflows inherits nothing.
    empty = await repo.list_schedules(str(org1), user_id=str(world["none"]))
    assert empty["items"] == [] and empty["total_count"] == 0


# ═════════════════════════════════════════════════════════════════════════
# Case 2 — direct-id fetch: foreign id indistinguishable from random UUID
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_2_foreign_id_identical_to_random_uuid(world):
    pool, org1 = world["pool"], world["org1"]
    foreign_id = str(world["a_custom"])
    random_id = str(uuid.uuid4())

    repo = world["repo"]
    assert await repo.get_schedule(foreign_id, str(org1), user_id=str(world["b"])) is None
    assert await repo.get_schedule(random_id, str(org1), user_id=str(world["b"])) is None

    # The actual HTTP response must be byte-identical for the two ids.
    user_b = _current_user(world["b"], org1, role="owner")
    foreign_response = await _api_get(pool, foreign_id, user_b)
    random_response = await _api_get(pool, random_id, user_b)
    assert foreign_response == random_response == (404, "Schedule not found")
    assert json.dumps(foreign_response, default=str) == json.dumps(
        random_response, default=str
    )

    # Control: the pipeline is not simply always-404 — the owner gets a 200.
    user_a = _current_user(world["a"], org1, role="owner")
    status, body = await _api_get(pool, foreign_id, user_a)
    assert status == 200 and str(body["id"]) == foreign_id


# ═════════════════════════════════════════════════════════════════════════
# Case 3 — mutation attempts change nothing, full-row snapshot identical
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_3_mutations_leave_owner_row_unchanged(world):
    repo, pool, org1 = world["repo"], world["pool"], world["org1"]
    target = str(world["a_custom"])
    b_id = str(world["b"])

    before = _snapshot(dict(await pool.fetchrow("SELECT * FROM schedules WHERE id = $1", target)))

    assert await repo.update_schedule(target, str(org1), user_id=b_id, title="HACKED") is None
    assert await repo.toggle_schedule(target, str(org1), False, user_id=b_id) is None
    assert await repo.delete_schedule(target, str(org1), user_id=b_id) is False
    with pytest.raises(ValueError):
        await repo.mark_schedule_run(target, org_id=str(org1), user_id=b_id)

    after = _snapshot(dict(await pool.fetchrow("SELECT * FROM schedules WHERE id = $1", target)))
    assert after == before, "a foreign principal changed a workflow row"

    # Same for a built-in: B cannot disable or delete A's copy.
    builtin = str(world["a_builtin"])
    builtin_before = _snapshot(
        dict(await pool.fetchrow("SELECT * FROM schedules WHERE id = $1", builtin))
    )
    assert await repo.toggle_schedule(builtin, str(org1), False, user_id=b_id) is None
    assert await repo.delete_schedule(builtin, str(org1), user_id=b_id) is False
    builtin_after = _snapshot(
        dict(await pool.fetchrow("SELECT * FROM schedules WHERE id = $1", builtin))
    )
    assert builtin_after == builtin_before


# ═════════════════════════════════════════════════════════════════════════
# Case 4 — cross-organization attempt behaves identically
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_4_cross_org_attempt_identical_and_untouched(world):
    repo, pool, org1, org2 = world["repo"], world["pool"], world["org1"], world["org2"]
    target = str(world["a_custom"])
    c_id = str(world["c"])

    before = _snapshot(dict(await pool.fetchrow("SELECT * FROM schedules WHERE id = $1", target)))

    # C naming org1 explicitly (a forged tenant) and C naming their own org:
    for attempted_org in (str(org1), str(org2)):
        assert await repo.get_schedule(target, attempted_org, user_id=c_id) is None
        assert await repo.update_schedule(target, attempted_org, user_id=c_id, title="X") is None
        assert await repo.toggle_schedule(target, attempted_org, False, user_id=c_id) is None
        assert await repo.delete_schedule(target, attempted_org, user_id=c_id) is False
        with pytest.raises(ValueError):
            await repo.mark_schedule_run(target, org_id=attempted_org, user_id=c_id)

    after = _snapshot(dict(await pool.fetchrow("SELECT * FROM schedules WHERE id = $1", target)))
    assert after == before

    # Org listing stays inside the org boundary.
    c_list = await repo.list_schedules(str(org2), user_id=c_id)
    assert _ids(c_list) == {str(i) for i in world["c_builtins"]}
    assert _ids(c_list).isdisjoint({str(i) for i in world["a_builtins"]})


# ═════════════════════════════════════════════════════════════════════════
# Case 5 — malformed / non-UUID ids: not-found, no leak, no 500
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_5_malformed_ids_same_not_found_no_500(world):
    pool, org1 = world["pool"], world["org1"]
    repo = world["repo"]
    b_id = str(world["b"])
    user_b = _current_user(world["b"], org1, role="owner")
    good_response = await _api_get(pool, str(uuid.uuid4()), user_b)

    for bad in MALFORMED_IDS:
        # Repository layer: treated exactly like a nonexistent id.
        assert await repo.get_schedule(bad, str(org1), user_id=b_id) is None
        assert await repo.update_schedule(bad, str(org1), user_id=b_id, title="x") is None
        assert await repo.delete_schedule(bad, str(org1), user_id=b_id) is False
        runs = await repo.list_runs(bad, org_id=str(org1), user_id=b_id)
        assert runs["items"] == [] and runs["total_count"] == 0

        # API layer: the same 404, never a 500 or a DB error leak.
        status, detail = await _api_get(pool, bad, user_b)
        assert status == 404, f"malformed id {bad!r} produced {status}, not 404"
        assert detail == "Schedule not found"
        assert json.dumps((status, detail), default=str) == json.dumps(
            good_response, default=str
        )

    # The injection-shaped id must not have dropped anything.
    assert await pool.fetchval("SELECT count(*) FROM schedules") is not None


# ═════════════════════════════════════════════════════════════════════════
# Case 6 — daemon path: never under the wrong identity, exactly-once polling
# ═════════════════════════════════════════════════════════════════════════


async def _make_due(pool, schedule_id: str) -> None:
    await pool.execute(
        """UPDATE schedules
           SET next_run_at = now() - interval '1 minute',
               enabled = true, status = 'active', trigger_type = 'schedule'
           WHERE id = $1""",
        schedule_id,
    )


@pytest.mark.asyncio
async def test_acceptance_6_daemon_isolation_and_exactly_once(world):
    repo, pool, org1 = world["repo"], world["pool"], world["org1"]
    target = str(world["a_custom"])

    # (a) A workflow owned by A is never triggered under B's identity.
    with pytest.raises(ValueError):
        await repo.mark_schedule_run(target, org_id=str(org1), user_id=str(world["b"]))
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM schedule_runs WHERE schedule_id = $1::uuid",
            uuid.UUID(target),
        )
        == 0
    )

    # (b) Two daemon pollers running concurrently fire the due workflow once.
    await _make_due(pool, target)

    async def _poll_once() -> list[str]:
        rows = await repo.get_due_schedules_for_org_system(str(org1))
        fired: list[str] = []
        for row in rows:
            try:
                run = await repo.mark_schedule_run(
                    str(row["id"]), org_id=str(org1), user_id=str(row["user_id"])
                )
            except ValueError:
                run = None
            if run is not None:
                fired.append(str(row["id"]))
        return fired

    first, second = await asyncio.gather(_poll_once(), _poll_once())
    fired = first + second
    assert fired == [target], f"expected exactly one firing, got {fired!r}"
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM schedule_runs WHERE schedule_id = $1::uuid",
            uuid.UUID(target),
        )
        == 1
    )


# ═════════════════════════════════════════════════════════════════════════
# Case 7 — no NULL-user / wildcard escape hatch
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_7_missing_scope_raises_and_legacy_null_skipped(world):
    from lucent.db.schedules import WorkflowScopeError

    repo, pool, org1 = world["repo"], world["pool"], world["org1"]
    target = str(world["a_custom"])

    calls = (
        lambda: repo.get_schedule(target, str(org1)),
        lambda: repo.get_schedule_with_runs(target, str(org1)),
        lambda: repo.list_schedules(str(org1)),
        lambda: repo.get_summary(str(org1)),
        lambda: repo.get_due_schedules(str(org1)),
        lambda: repo.update_schedule(target, str(org1), title="x"),
        lambda: repo.toggle_schedule(target, str(org1), False),
        lambda: repo.delete_schedule(target, str(org1)),
        lambda: repo.mark_schedule_run(target, org_id=str(org1)),
        lambda: repo.list_runs(target, org_id=str(org1)),
    )
    for call in calls:
        with pytest.raises(WorkflowScopeError):
            await call()

    # A legacy ownerless (org-global) due row is skipped by the system-plane
    # enumeration, never handed to an arbitrary caller.
    legacy_id = uuid.uuid4()
    await pool.execute(
        """INSERT INTO schedules
               (id, organization_id, title, user_id, is_system, enabled, status,
                trigger_type, next_run_at)
           VALUES ($1, $2::uuid, 'legacy org-global', NULL, true, true, 'active',
                   'schedule', now() - interval '1 minute')""",
        legacy_id,
        org1,
    )
    due_rows = await repo.get_due_schedules_for_org_system(str(org1))
    assert str(legacy_id) not in {str(r["id"]) for r in due_rows}
    assert all(row["user_id"] is not None for row in due_rows)


# ═════════════════════════════════════════════════════════════════════════
# Case 8 — seeding is one-copy-per-user, even against a forced duplicate
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_acceptance_8_seeding_never_duplicates_for_a_user(world):
    asyncpg = pytest.importorskip("asyncpg")
    from lucent.builtin_workflows import (
        BUILTIN_WORKFLOW_KEYS,
        ensure_builtin_workflows,
    )

    pool, org1 = world["pool"], world["org1"]
    user = await _add_user(pool, org1)

    first = await ensure_builtin_workflows(org1, user, pool=pool)
    assert first["created"] == len(BUILTIN_WORKFLOW_KEYS)

    def _rows():
        return pool.fetch(
            "SELECT * FROM schedules WHERE organization_id = $1::uuid "
            "AND user_id = $2::uuid AND is_system = true ORDER BY builtin_key",
            org1,
            user,
        )

    rows_first = [dict(r) for r in await _rows()]
    assert len(rows_first) == len(BUILTIN_WORKFLOW_KEYS)
    assert {r["builtin_key"] for r in rows_first} == set(BUILTIN_WORKFLOW_KEYS)
    snapshot_first = _snapshot(
        [{k: r[k] for k in ("id", "builtin_key", "created_at", "next_run_at")} for r in rows_first]
    )

    # A repeat call is a strict no-op: no new rows, identical timestamps.
    second = await ensure_builtin_workflows(org1, user, pool=pool)
    assert second["created"] == 0
    assert second["existing"] == len(BUILTIN_WORKFLOW_KEYS)
    snapshot_second = _snapshot(
        [
            {k: dict(r)[k] for k in ("id", "builtin_key", "created_at", "next_run_at")}
            for r in await _rows()
        ]
    )
    assert snapshot_second == snapshot_first

    # Forced duplicate: bypass the seeder's ON CONFLICT guard and insert a
    # second copy of the same built-in for the same user, with a different
    # title. The durable (org, user, builtin_key) uniqueness must reject it.
    source = str(rows_first[0]["id"])
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(
            """INSERT INTO schedules (
                   organization_id, title, description, agent_type, schedule_type,
                   interval_seconds, cron_expression, next_run_at, prompt, created_by,
                   user_id, is_system, builtin_key, enabled, trigger_type,
                   trigger_config, request_template, actions, review_instructions)
               SELECT organization_id, title || ' (forced duplicate)', description,
                   agent_type, schedule_type, interval_seconds, cron_expression,
                   next_run_at, prompt, created_by, user_id, is_system, builtin_key,
                   enabled, trigger_type, trigger_config, request_template, actions,
                   review_instructions
               FROM schedules WHERE id = $1""",
            source,
        )

    assert len([dict(r) for r in await _rows()]) == len(BUILTIN_WORKFLOW_KEYS)
