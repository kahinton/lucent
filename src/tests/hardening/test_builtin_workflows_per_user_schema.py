"""Isolated-database tests for migration 177 (per-user built-in workflows).

These tests exercise the *schema* guarantees that make per-user built-ins
safe: the provably-safe backfill and the COALESCE uniqueness index. They run
only against a database explicitly named for testing via
``LUCENT_SCHEDULES_TEST_DATABASE_URL``. They deliberately do NOT read
``DATABASE_URL`` or ``DAEMON_DATABASE_URL`` — the live database is never a
fallback. With no test DSN the whole module skips.

Every row is created under a fresh random organization and deleted in
teardown, so a shared scratch cluster is left exactly as found.
"""

from __future__ import annotations

import os
import uuid

import pytest

TEST_DSN_ENV = "LUCENT_SCHEDULES_TEST_DATABASE_URL"

# The safe backfill from migration 177, restricted to the fixture organization
# so the test cannot touch any other tenant's rows.
BACKFILL_SQL = """
UPDATE schedules s
SET user_id = s.created_by
FROM users u
WHERE s.user_id IS NULL
  AND s.is_system IS NOT TRUE
  AND s.created_by IS NOT NULL
  AND s.organization_id = $1::uuid
  AND u.id = s.created_by
  AND u.role <> 'daemon'
  AND (u.external_id IS NULL OR u.external_id NOT LIKE 'daemon-service:%')
"""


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
        yield created
    finally:
        await created.close()


@pytest.fixture
async def org(pool):
    org_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO organizations (id, name) VALUES ($1, $2)",
        org_id,
        f"builtin-workflows-test-{org_id}",
    )
    try:
        yield org_id
    finally:
        # schedules.organization_id has no ON DELETE CASCADE (migration 016).
        await pool.execute("DELETE FROM schedules WHERE organization_id = $1", org_id)
        await pool.execute("DELETE FROM users WHERE organization_id = $1", org_id)
        await pool.execute("DELETE FROM organizations WHERE id = $1", org_id)


async def _add_user(
    pool, org_id: uuid.UUID, *, role: str = "member", external_id: str | None = None
) -> uuid.UUID:
    user_id = uuid.uuid4()
    await pool.execute(
        """INSERT INTO users
               (id, organization_id, external_id, provider, email, display_name, role)
           VALUES ($1, $2, $3, 'local', $4, $5, $6)""",
        user_id,
        org_id,
        external_id or f"test-{user_id}",
        f"{user_id}@example.test",
        f"test-{user_id}",
        role,
    )
    return user_id


async def _add_schedule(
    pool,
    org_id: uuid.UUID,
    title: str,
    *,
    created_by: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    is_system: bool = False,
    builtin_key: str | None = None,
) -> uuid.UUID:
    schedule_id = uuid.uuid4()
    await pool.execute(
        """INSERT INTO schedules
               (id, organization_id, title, created_by, user_id, is_system, builtin_key)
           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        schedule_id,
        org_id,
        title,
        created_by,
        user_id,
        is_system,
        builtin_key,
    )
    return schedule_id


@pytest.mark.asyncio
async def test_backfill_assigns_real_creator(pool, org):
    owner = await _add_user(pool, org)
    schedule_id = await _add_schedule(pool, org, "my workflow", created_by=owner)

    await pool.execute(BACKFILL_SQL, org)

    assert await pool.fetchval(
        "SELECT user_id FROM schedules WHERE id = $1", schedule_id
    ) == owner


@pytest.mark.asyncio
async def test_backfill_skips_daemon_and_system_rows(pool, org):
    daemon = await _add_user(
        pool, org, role="daemon", external_id=f"daemon-service:{org}"
    )
    on_behalf = await _add_schedule(pool, org, "org workflow", created_by=daemon)
    builtin = await _add_schedule(
        pool, org, "Cognitive Planning", created_by=daemon, is_system=True
    )

    await pool.execute(BACKFILL_SQL, org)

    for schedule_id in (on_behalf, builtin):
        assert (
            await pool.fetchval(
                "SELECT user_id FROM schedules WHERE id = $1", schedule_id
            )
            is None
        )


@pytest.mark.asyncio
async def test_backfill_leaves_existing_owner_alone(pool, org):
    real_owner = await _add_user(pool, org)
    other = await _add_user(pool, org)
    schedule_id = await _add_schedule(
        pool, org, "already owned", created_by=real_owner, user_id=other
    )

    await pool.execute(BACKFILL_SQL, org)

    assert await pool.fetchval(
        "SELECT user_id FROM schedules WHERE id = $1", schedule_id
    ) == other


@pytest.mark.asyncio
async def test_one_copy_of_a_builtin_per_user(pool, org):
    asyncpg = pytest.importorskip("asyncpg")
    user_a = await _add_user(pool, org)
    user_b = await _add_user(pool, org)

    await _add_schedule(
        pool, org, "Cognitive Planning", user_id=user_a,
        is_system=True, builtin_key="cognitive_planning",
    )
    # Same user, same built-in, different title: still a duplicate by key.
    with pytest.raises(asyncpg.UniqueViolationError):
        await _add_schedule(
            pool, org, "Cognitive Planning (renamed)", user_id=user_a,
            is_system=True, builtin_key="cognitive_planning",
        )
    # A different user legitimately owns their own copy.
    await _add_schedule(
        pool, org, "Cognitive Planning", user_id=user_b,
        is_system=True, builtin_key="cognitive_planning",
    )


@pytest.mark.asyncio
async def test_legacy_null_owner_builtin_is_still_deduplicated(pool, org):
    asyncpg = pytest.importorskip("asyncpg")
    await _add_schedule(pool, org, "Shadow Forget Scoring", is_system=True)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _add_schedule(pool, org, "Shadow Forget Scoring", is_system=True)
