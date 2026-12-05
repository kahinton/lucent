"""Seeding guarantees for per-user built-in workflows.

Runs only against the isolated scratch database named by
``LUCENT_SCHEDULES_TEST_DATABASE_URL``. It deliberately never reads
``DATABASE_URL`` or ``DAEMON_DATABASE_URL``: the live database is not a
fallback, and the whole module skips when the test DSN is absent.

Covers the durability contract of :func:`ensure_builtin_workflows`:

* one row per built-in for a user;
* a second call is a byte-identical no-op;
* four concurrent calls still produce exactly one row per built-in;
* a second user receives independent copies;
* one user's copies are invisible under another user's owner predicate;
* an injected mid-seed failure leaves zero duplicates (transaction rollback).
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

import lucent.builtin_workflows as builtin_workflows
from lucent.builtin_workflows import (
    BUILTIN_WORKFLOW_KEYS,
    ensure_builtin_workflows,
)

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
        dsn=dsn, min_size=1, max_size=8, init=_init_connection
    )
    try:
        yield created
    finally:
        await created.close()


@pytest.fixture
async def org(pool):
    org_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO organizations (id, name) VALUES ($1, $2)",
        org_id,
        f"builtin-seed-test-{org_id}",
    )
    try:
        yield org_id
    finally:
        await pool.execute(
            "DELETE FROM schedules WHERE organization_id = $1", org_id
        )
        await pool.execute("DELETE FROM users WHERE organization_id = $1", org_id)
        await pool.execute("DELETE FROM organizations WHERE id = $1", org_id)


async def _add_user(pool, org_id: uuid.UUID) -> uuid.UUID:
    user_id = uuid.uuid4()
    await pool.execute(
        """INSERT INTO users
               (id, organization_id, external_id, provider, email, display_name, role)
           VALUES ($1, $2, $3, 'local', $4, $5, 'member')""",
        user_id,
        org_id,
        f"test-{user_id}",
        f"{user_id}@example.test",
        f"test-{user_id}",
    )
    return user_id


async def _rows_for(pool, org_id: uuid.UUID, user_id: uuid.UUID) -> list[dict]:
    return [
        dict(row)
        for row in await pool.fetch(
            """SELECT id, builtin_key, title, created_at, updated_at, next_run_at
               FROM schedules
               WHERE organization_id = $1 AND user_id = $2 AND is_system = true
               ORDER BY builtin_key""",
            org_id,
            user_id,
        )
    ]


def test_builtin_catalog_is_exactly_two_workflows():
    """The seeded per-user set is Cognitive Planning + Learning Extraction."""
    assert set(BUILTIN_WORKFLOW_KEYS) == {
        "cognitive_planning",
        "learning_extraction",
    }
    assert "experience_compression" not in BUILTIN_WORKFLOW_KEYS
    assert "shadow_forget_scoring" not in BUILTIN_WORKFLOW_KEYS


@pytest.mark.asyncio
async def test_one_row_per_builtin(pool, org):
    user = await _add_user(pool, org)

    result = await ensure_builtin_workflows(org, user, pool=pool)

    rows = await _rows_for(pool, org, user)
    assert result["created"] == len(BUILTIN_WORKFLOW_KEYS)
    assert result["total"] == len(BUILTIN_WORKFLOW_KEYS)
    assert len(rows) == len(BUILTIN_WORKFLOW_KEYS)
    assert {row["builtin_key"] for row in rows} == set(BUILTIN_WORKFLOW_KEYS)


@pytest.mark.asyncio
async def test_second_call_is_a_byte_identical_noop(pool, org):
    user = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user, pool=pool)
    before = await _rows_for(pool, org, user)

    result = await ensure_builtin_workflows(org, user, pool=pool)

    after = await _rows_for(pool, org, user)
    assert result["created"] == 0
    assert result["existing"] == len(BUILTIN_WORKFLOW_KEYS)
    assert before == after


@pytest.mark.asyncio
async def test_four_concurrent_calls_produce_one_row_each(pool, org):
    user = await _add_user(pool, org)

    results = await asyncio.gather(
        *(ensure_builtin_workflows(org, user, pool=pool) for _ in range(4))
    )

    rows = await _rows_for(pool, org, user)
    assert sum(result["created"] for result in results) == len(BUILTIN_WORKFLOW_KEYS)
    assert len(rows) == len(BUILTIN_WORKFLOW_KEYS)
    assert {row["builtin_key"] for row in rows} == set(BUILTIN_WORKFLOW_KEYS)


@pytest.mark.asyncio
async def test_second_user_gets_independent_copies(pool, org):
    user_a = await _add_user(pool, org)
    user_b = await _add_user(pool, org)

    await ensure_builtin_workflows(org, user_a, pool=pool)
    await ensure_builtin_workflows(org, user_b, pool=pool)

    rows_a = await _rows_for(pool, org, user_a)
    rows_b = await _rows_for(pool, org, user_b)
    ids_a = {row["id"] for row in rows_a}
    ids_b = {row["id"] for row in rows_b}

    assert len(rows_a) == len(rows_b) == len(BUILTIN_WORKFLOW_KEYS)
    assert ids_a.isdisjoint(ids_b)
    assert {row["builtin_key"] for row in rows_a} == set(BUILTIN_WORKFLOW_KEYS)
    assert {row["builtin_key"] for row in rows_b} == set(BUILTIN_WORKFLOW_KEYS)


@pytest.mark.asyncio
async def test_one_users_copies_are_invisible_to_another(pool, org):
    user_a = await _add_user(pool, org)
    user_b = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user_a, pool=pool)
    await ensure_builtin_workflows(org, user_b, pool=pool)

    # The owner predicate used by ScheduleRepository.list_schedules(): a user
    # sees only rows whose user_id is their own.
    visible_to_b = [
        dict(row)
        for row in await pool.fetch(
            """SELECT id, builtin_key FROM schedules
               WHERE organization_id = $1 AND user_id = $2""",
            org,
            user_b,
        )
    ]
    ids_a = {row["id"] for row in await _rows_for(pool, org, user_a)}
    ids_b = {row["id"] for row in visible_to_b}

    assert len(visible_to_b) == len(BUILTIN_WORKFLOW_KEYS)
    assert ids_b.isdisjoint(ids_a)


@pytest.mark.asyncio
async def test_mid_seed_failure_leaves_zero_duplicates(pool, org, monkeypatch):
    user = await _add_user(pool, org)
    calls = {"count": 0}
    real_insert = builtin_workflows._insert_builtin_workflow_row

    async def flaky_insert(conn, values):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("injected mid-seed failure")
        return await real_insert(conn, values)

    monkeypatch.setattr(
        builtin_workflows, "_insert_builtin_workflow_row", flaky_insert
    )

    with pytest.raises(RuntimeError, match="injected mid-seed failure"):
        await ensure_builtin_workflows(org, user, pool=pool)

    # The transaction rolled back: the first insert is gone with the failure.
    rows = await _rows_for(pool, org, user)
    assert rows == []
