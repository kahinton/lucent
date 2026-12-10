"""Catalog action refresh for per-user built-in workflows.

Runs only against the isolated scratch database named by
``LUCENT_SCHEDULES_TEST_DATABASE_URL``. It deliberately never reads
``DATABASE_URL`` or ``DAEMON_DATABASE_URL``: the live database is not a
fallback, and the DB-backed tests skip when the test DSN is absent.

Covers the upgrade contract added on top of insert-only seeding:

* a legacy single-action seeded row is upgraded to the catalog's two actions
  in place, with id/created_at/created_by/user_id/run_count/last_run_at
  byte-identical;
* a second refresh run writes nothing;
* a user with no rows still receives the two-action catalog fresh;
* a user-authored (non built-in) schedule is never touched;
* the backfill's ``--refresh-actions`` dry run and ``--verify-actions`` report
  the gap without writing.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import pytest

import lucent.builtin_workflows as builtin_workflows
import lucent.builtin_workflows_backfill as backfill
from lucent.builtin_workflows import (
    BUILTIN_WORKFLOW_KEYS,
    catalog_sync_values,
    ensure_builtin_workflows,
)

TEST_DSN_ENV = "LUCENT_SCHEDULES_TEST_DATABASE_URL"
KYLE_KEY = "cognitive_planning"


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
        f"builtin-action-refresh-test-{org_id}",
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
        f"refresh-test-{user_id}",
        f"{user_id}@example.test",
        f"refresh-test-{user_id}",
    )
    return user_id


async def _builtin_row(pool, org_id, user_id, key: str) -> dict[str, Any]:
    row = await pool.fetchrow(
        """SELECT id, created_at, updated_at, created_by, user_id, run_count,
                  last_run_at, actions
           FROM schedules
           WHERE organization_id = $1 AND user_id = $2
             AND is_system = true AND builtin_key = $3""",
        org_id,
        user_id,
        key,
    )
    assert row is not None
    return dict(row)


async def _actions_of(pool, org_id, user_id, key: str) -> list[Any]:
    return await pool.fetchval(
        """SELECT actions FROM schedules
           WHERE organization_id = $1 AND user_id = $2
             AND is_system = true AND builtin_key = $3""",
        org_id,
        user_id,
        key,
    )


def _catalog_actions(org_id, key: str) -> list[Any]:
    return json.loads(catalog_sync_values(org_id)[key]["actions"])


async def _make_legacy_single_action(pool, org_id, user_id, key: str) -> None:
    """Simulate the pre-gate seeded definition: the model action only."""
    catalog = _catalog_actions(org_id, key)
    assert len(catalog) == 2, "the catalog is expected to carry gate + model"
    await pool.execute(
        """UPDATE schedules
           SET actions = ($4::text)::jsonb, run_count = 9, last_run_at = $5
           WHERE organization_id = $1 AND user_id = $2
             AND is_system = true AND builtin_key = $3""",
        org_id,
        user_id,
        key,
        json.dumps(catalog[1:]),
        datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )


# ── In-place upgrade contract ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_single_action_row_upgraded_to_two_in_place(pool, org):
    user = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user, pool=pool)
    await _make_legacy_single_action(pool, org, user, KYLE_KEY)

    before = await _builtin_row(pool, org, user, KYLE_KEY)
    assert len(_catalog_actions(org, KYLE_KEY)) == 2
    assert before["actions"] == _catalog_actions(org, KYLE_KEY)[1:]

    result = await ensure_builtin_workflows(
        org, user, pool=pool, refresh_actions=True
    )

    after = await _builtin_row(pool, org, user, KYLE_KEY)
    assert result["refreshed"] == 1
    assert after["actions"] == _catalog_actions(org, KYLE_KEY)
    assert len(after["actions"]) == 2

    for column in (
        "id",
        "created_at",
        "created_by",
        "user_id",
        "run_count",
        "last_run_at",
    ):
        assert after[column] == before[column], f"{column} must not change"


@pytest.mark.asyncio
async def test_second_refresh_run_changes_nothing(pool, org):
    user = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user, pool=pool)
    await _make_legacy_single_action(pool, org, user, KYLE_KEY)

    first = await ensure_builtin_workflows(
        org, user, pool=pool, refresh_actions=True
    )
    first_row = await _builtin_row(pool, org, user, KYLE_KEY)
    first_actions = json.dumps(first_row["actions"], sort_keys=True)

    second = await ensure_builtin_workflows(
        org, user, pool=pool, refresh_actions=True
    )
    second_row = await _builtin_row(pool, org, user, KYLE_KEY)

    assert first["refreshed"] == 1
    assert second["refreshed"] == 0
    assert second["existing"] == len(BUILTIN_WORKFLOW_KEYS)
    assert json.dumps(second_row["actions"], sort_keys=True) == first_actions
    # A no-op refresh does not even touch updated_at.
    assert second_row["updated_at"] == first_row["updated_at"]


@pytest.mark.asyncio
async def test_user_with_no_rows_created_with_two_actions(pool, org):
    default_user = await _add_user(pool, org)
    refresh_user = await _add_user(pool, org)

    plain = await ensure_builtin_workflows(org, default_user, pool=pool)
    upgraded = await ensure_builtin_workflows(
        org, refresh_user, pool=pool, refresh_actions=True
    )

    assert plain["created"] == len(BUILTIN_WORKFLOW_KEYS)
    assert plain["refreshed"] == 0
    assert upgraded["created"] == len(BUILTIN_WORKFLOW_KEYS)
    assert upgraded["refreshed"] == 0

    for user_id in (default_user, refresh_user):
        for key in BUILTIN_WORKFLOW_KEYS:
            actions = await _actions_of(pool, org, user_id, key)
            assert actions == _catalog_actions(org, key)
            assert len(actions) == 2


@pytest.mark.asyncio
async def test_user_authored_schedule_never_touched(pool, org):
    user = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user, pool=pool)

    custom_actions = [{"action_type": "task", "title": "my custom step"}]
    custom_id = uuid.uuid4()
    # Not a built-in: no key at all.
    await pool.execute(
        """INSERT INTO schedules
               (id, organization_id, created_by, user_id, title, description,
                agent_type, schedule_type, interval_seconds, next_run_at,
                prompt, is_system, actions)
           VALUES ($1, $2, $3, $3, 'My custom workflow', '', 'lucent',
                   'interval', 3600, now(), 'do it', false, ($4::text)::jsonb)""",
        custom_id,
        org,
        user,
        json.dumps(custom_actions),
    )
    # Looks like a built-in key but is not ``is_system``: still user-authored.
    spoof_id = uuid.uuid4()
    await pool.execute(
        """INSERT INTO schedules
               (id, organization_id, created_by, user_id, title, description,
                agent_type, schedule_type, interval_seconds, next_run_at,
                prompt, is_system, builtin_key, actions)
           VALUES ($1, $2, $3, $3, 'Spoofed title', '', 'lucent',
                   'interval', 3600, now(), 'do it', false, $4,
                   ($5::text)::jsonb)""",
        spoof_id,
        org,
        user,
        KYLE_KEY,
        json.dumps(custom_actions),
    )

    await ensure_builtin_workflows(org, user, pool=pool, refresh_actions=True)

    for row_id in (custom_id, spoof_id):
        stored = await pool.fetchval(
            "SELECT actions FROM schedules WHERE id = $1", row_id
        )
        assert stored == custom_actions


# ── Backfill reporting ───────────────────────────────────────────────────


@asynccontextmanager
async def _pool_scope(pool):
    async with pool.acquire() as conn:
        yield conn


@pytest.fixture
def patched_pool(monkeypatch, pool):
    """Route both modules' process-pool accessors at the test pool."""
    monkeypatch.setattr(backfill, "scoped_acquire", lambda **kw: _pool_scope(pool))
    monkeypatch.setattr(
        builtin_workflows, "scoped_acquire", lambda **kw: _pool_scope(pool)
    )
    return pool


@pytest.mark.asyncio
async def test_refresh_actions_dry_run_reports_counts_without_writing(
    patched_pool, pool, org
):
    user = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user, pool=pool)
    await _make_legacy_single_action(pool, org, user, KYLE_KEY)
    before = await _builtin_row(pool, org, user, KYLE_KEY)

    report = await backfill.run_refresh_actions([str(org)], apply=False)

    assert report["mode"] == "refresh-actions-dry-run"
    rows = [
        row
        for organization in report["organizations"]
        for row in organization["rows"]
        if row["user_id"] == str(user) and row["builtin_key"] == KYLE_KEY
    ]
    assert len(rows) == 1
    assert rows[0]["before_actions"] == 1
    assert rows[0]["after_actions"] == 2
    assert rows[0]["changed"] is True
    assert report["totals"]["rows_needing_refresh"] == 1
    assert report["totals"]["rows_refreshed"] == 0

    after = await _builtin_row(pool, org, user, KYLE_KEY)
    assert after["actions"] == before["actions"]  # dry run wrote nothing


@pytest.mark.asyncio
async def test_verify_actions_reports_gap_then_clears_after_apply(
    patched_pool, pool, org
):
    user = await _add_user(pool, org)
    await ensure_builtin_workflows(org, user, pool=pool)
    await _make_legacy_single_action(pool, org, user, KYLE_KEY)

    verify_before = await backfill.run_verify_actions([str(org)])
    assert verify_before["ok"] is False
    assert verify_before["totals"]["rows_mismatched"] == 1
    assert verify_before["mismatches"][0]["builtin_key"] == KYLE_KEY
    assert verify_before["mismatches"][0]["actual_actions"] == 1
    assert verify_before["mismatches"][0]["expected_actions"] == 2

    applied = await backfill.run_refresh_actions([str(org)], apply=True)
    assert applied["mode"] == "refresh-actions-apply"
    assert applied["totals"]["rows_refreshed"] == 1
    assert applied["errors"] == []

    verify_after = await backfill.run_verify_actions([str(org)])
    assert verify_after["ok"] is True
    assert verify_after["totals"]["rows_mismatched"] == 0


def test_cli_rejects_verify_actions_with_writers():
    assert (
        backfill.main(
            ["--verify-actions", "--refresh-actions", "--database-url", "x"]
        )
        == backfill.EXIT_CONFIG
    )
    assert (
        backfill.main(["--verify-actions", "--apply", "--database-url", "x"])
        == backfill.EXIT_CONFIG
    )


def test_cli_exposes_refresh_and_verify_action_flags():
    parser = backfill._build_parser()
    args = parser.parse_args(["--refresh-actions"])
    assert args.refresh_actions is True and args.apply is False
    args = parser.parse_args(["--refresh-actions", "--apply"])
    assert args.refresh_actions is True and args.apply is True
    args = parser.parse_args(["--verify-actions"])
    assert args.verify_actions is True
