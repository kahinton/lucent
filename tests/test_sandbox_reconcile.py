"""Integration tests for sandbox/backend reconciliation.

These run against the isolated PostgreSQL test database (``db_pool``) and a fake
backend, so no Docker is required. What is exercised is the property that makes
usage accounting safe: a row whose container is gone is closed at **zero**
duration (it can never become billable), a container the database forgot is
recorded over its real interval and destroyed, and a repeated or concurrent
sweep cannot double-close anything.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from lucent.db import OrganizationRepository
from lucent.sandbox.manager import SandboxManager
from lucent.sandbox.models import SandboxConfig, SandboxInfo, SandboxStatus
from lucent.services.sandbox_reconcile import (
    IN_FLIGHT_GRACE_SECONDS,
    SandboxReconciler,
)
from lucent.services.sandbox_reconcile import (
    confirmed_live_ids as module_confirmed_live_ids,
)

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


class FakeSandboxBackend:
    """Minimal stand-in for SandboxBackend: list containers, destroy them."""

    def __init__(self, infos=(), *, list_error: Exception | None = None):
        self.infos = list(infos)
        self.list_error = list_error
        self.destroyed: list[str] = []

    async def list_all(self):
        if self.list_error is not None:
            raise self.list_error
        return list(self.infos)

    async def destroy(self, sandbox_id: str):
        self.destroyed.append(sandbox_id)
        self.infos = [info for info in self.infos if info.id != sandbox_id]


def _container(sandbox_id: str, *, age_seconds: int = 3600) -> SandboxInfo:
    return SandboxInfo(
        id=sandbox_id,
        name=f"container-{sandbox_id[:8]}",
        status=SandboxStatus.READY,
        config=SandboxConfig(),
        created_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )


@pytest_asyncio.fixture
async def reconcile_env(db_pool, delete_test_organizations):
    prefix = f"sr_{uuid4().hex[:8]}_"
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}org")
    env = {
        "pool": db_pool,
        "org": org,
        "prefix": prefix,
        "sandbox_ids": [],
    }

    async def _insert_row(
        *,
        status: str = "ready",
        created_at: datetime | None = None,
        cpu_limit: float = 2.0,
        sandbox_id: str | None = None,
    ) -> str:
        sandbox_id = str(sandbox_id or uuid4())
        config = {
            "cpu_limit": cpu_limit,
            "memory_limit": "512m",
            "name": f"test-{sandbox_id[:8]}",
        }
        await db_pool.execute(
            """
            INSERT INTO sandboxes
                (id, name, status, image, config, organization_id, created_at)
            VALUES ($1, $2, $3, 'python:3.12-slim', $4::jsonb, $5, $6)
            """,
            UUID(sandbox_id),
            f"test-{sandbox_id[:8]}",
            status,
            # The pool registers jsonb's encoder as json.dumps, so pass the
            # object itself — passing a pre-encoded string would double-encode.
            config,
            UUID(str(org["id"])),
            created_at or (datetime.now(UTC) - timedelta(days=30)),
        )
        env["sandbox_ids"].append(sandbox_id)
        return sandbox_id

    env["insert_row"] = _insert_row
    yield env

    async with db_pool.acquire() as conn:
        if env["sandbox_ids"]:
            await conn.execute(
                "DELETE FROM resource_usage_events WHERE sandbox_id = ANY($1::text[])",
                env["sandbox_ids"],
            )
        await conn.execute(
            "DELETE FROM sandboxes WHERE organization_id = $1", UUID(str(org["id"]))
        )
        await delete_test_organizations(conn, [f"{prefix}%"])


async def _ledger_rows(pool, sandbox_ids: list[str]):
    return await pool.fetch(
        """
        SELECT sandbox_id, started_at, ended_at, duration_seconds, outcome,
               cpu_limit, organization_id
        FROM resource_usage_events
        WHERE sandbox_id = ANY($1::text[])
        ORDER BY sandbox_id
        """,
        sandbox_ids,
    )


# ---------------------------------------------------------------------------
# The load-bearing case: stale rows close at zero, live rows are confirmed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_rows_close_at_zero_live_rows_are_confirmed(reconcile_env):
    env = reconcile_env
    pool = env["pool"]

    stale_ids = [
        await env["insert_row"](status=status)
        for status in ("creating", "ready", "running")
    ]
    live_ids = [
        await env["insert_row"](status="ready"),
        await env["insert_row"](status="running"),
    ]

    backend = FakeSandboxBackend([_container(sid) for sid in live_ids])
    reconciler = SandboxReconciler(backend)

    result = await reconciler.reconcile()

    assert result.ok is True
    assert set(result.confirmed_live) == set(live_ids)
    assert {item.sandbox_id for item in result.stale} == set(stale_ids)
    assert result.closed_count == 3
    assert backend.destroyed == []

    # Rows with no container are terminal; rows with one are untouched.
    stale_rows = await pool.fetch(
        "SELECT status, destroyed_at FROM sandboxes WHERE id = ANY($1::uuid[])",
        [UUID(sid) for sid in stale_ids],
    )
    assert all(row["status"] == "failed" for row in stale_rows)
    assert all(row["destroyed_at"] is not None for row in stale_rows)

    live_rows = await pool.fetch(
        "SELECT status FROM sandboxes WHERE id = ANY($1::uuid[])",
        [UUID(sid) for sid in live_ids],
    )
    assert all(row["status"] in ("ready", "running") for row in live_rows)

    # The ledger says zero for every stale row, regardless of its age.
    ledger = await _ledger_rows(pool, stale_ids)
    assert len(ledger) == 3
    assert {row["sandbox_id"] for row in ledger} == set(stale_ids)
    assert all(row["duration_seconds"] == 0 for row in ledger)
    assert all(row["outcome"] == "failed" for row in ledger)

    # ... whereas an interval derived from created_at would have billed months.
    phantom_cpu_hours = await pool.fetchval(
        """
        SELECT COALESCE(
            SUM((config->>'cpu_limit')::numeric
                * EXTRACT(EPOCH FROM (NOW() - created_at)) / 3600.0), 0)
        FROM sandboxes
        WHERE id = ANY($1::uuid[])
        """,
        [UUID(sid) for sid in stale_ids],
    )
    billed_cpu_hours = await pool.fetchval(
        """
        SELECT COALESCE(SUM(cpu_limit * duration_seconds) / 3600.0, 0)
        FROM resource_usage_events
        WHERE sandbox_id = ANY($1::text[])
        """,
        stale_ids,
    )
    assert float(phantom_cpu_hours) > 1000
    assert float(billed_cpu_hours) == 0

    # A second sweep is a no-op: nothing left to close, nothing destroyed.
    ledger_before = await pool.fetchval(
        "SELECT COUNT(*) FROM resource_usage_events WHERE sandbox_id = ANY($1::text[])",
        stale_ids + live_ids,
    )
    second = await reconciler.reconcile()
    assert second.stale == ()
    assert second.orphans == ()
    assert second.closed_count == 0
    assert backend.destroyed == []
    ledger_after = await pool.fetchval(
        "SELECT COUNT(*) FROM resource_usage_events WHERE sandbox_id = ANY($1::text[])",
        stale_ids + live_ids,
    )
    assert ledger_after == ledger_before


@pytest.mark.asyncio
async def test_manager_exposes_the_confirmed_live_set(reconcile_env):
    env = reconcile_env
    live_id = await env["insert_row"]()

    manager = SandboxManager(backend=FakeSandboxBackend([_container(live_id)]))
    result = await manager.reconcile()

    assert result.confirmed_live == (live_id,)
    assert manager.confirmed_live_ids == frozenset({live_id})
    assert manager.is_confirmed_live(live_id) is True
    assert manager.is_confirmed_live(str(uuid4())) is False
    # The module-level accessor is what task 4's service / task 7's gate reads.
    assert module_confirmed_live_ids() == frozenset({live_id})


@pytest.mark.asyncio
async def test_backend_unreachable_changes_nothing(reconcile_env):
    env = reconcile_env
    pool = env["pool"]
    stale_id = await env["insert_row"](status="ready")

    backend = FakeSandboxBackend(
        [], list_error=RuntimeError("cannot connect to the Docker daemon")
    )
    result = await SandboxReconciler(backend).reconcile()

    assert result.ok is False
    assert result.skipped_reason.startswith("backend_unreachable")
    assert result.closed_count == 0
    assert result.orphan_count == 0
    assert backend.destroyed == []

    row = await pool.fetchrow(
        "SELECT status, destroyed_at FROM sandboxes WHERE id = $1", UUID(stale_id)
    )
    assert row["status"] == "ready"
    assert row["destroyed_at"] is None
    assert await _ledger_rows(pool, [stale_id]) == []


@pytest.mark.asyncio
async def test_hung_backend_times_out_as_unreachable_and_changes_nothing(
    reconcile_env, monkeypatch
):
    env = reconcile_env
    pool = env["pool"]
    stale_id = await env["insert_row"](status="ready")

    class HangingBackend:
        async def list_all(self):
            await asyncio.sleep(30)

        async def destroy(self, sandbox_id):  # pragma: no cover - never reached
            raise AssertionError("a hung backend must not destroy anything")

    monkeypatch.setattr(
        "lucent.services.sandbox_reconcile.BACKEND_LIST_TIMEOUT_SECONDS", 0.01
    )
    result = await SandboxReconciler(HangingBackend()).reconcile()

    assert result.ok is False
    assert result.skipped_reason.startswith("backend_unreachable")
    row = await pool.fetchrow(
        "SELECT status FROM sandboxes WHERE id = $1", UUID(stale_id)
    )
    assert row["status"] == "ready"
    assert await _ledger_rows(pool, [stale_id]) == []


# ---------------------------------------------------------------------------
# Abandoned containers: real usage is recorded, then destroyed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orphan_container_is_recorded_over_its_real_interval_and_destroyed(
    reconcile_env,
):
    env = reconcile_env
    pool = env["pool"]
    orphan_id = str(uuid4())
    env["sandbox_ids"].append(orphan_id)

    backend = FakeSandboxBackend([_container(orphan_id, age_seconds=7200)])
    result = await SandboxReconciler(backend).reconcile()

    assert result.orphan_count == 1
    assert backend.destroyed == [orphan_id]
    assert result.confirmed_live == ()

    ledger = await _ledger_rows(pool, [orphan_id])
    assert len(ledger) == 1
    row = ledger[0]
    assert row["outcome"] == "destroyed"
    # The interval is the container's real lifetime (creation time → now), not
    # a zero-length close and not a guess from a missing DB row.
    assert 7100 <= row["duration_seconds"] <= 7300
    assert row["organization_id"] is None


@pytest.mark.asyncio
async def test_fresh_container_without_a_row_is_deferred_not_destroyed(
    reconcile_env,
):
    env = reconcile_env
    pool = env["pool"]
    new_id = str(uuid4())
    env["sandbox_ids"].append(new_id)

    backend = FakeSandboxBackend(
        [_container(new_id, age_seconds=IN_FLIGHT_GRACE_SECONDS // 2)]
    )
    result = await SandboxReconciler(backend).reconcile()

    assert new_id in result.deferred
    assert backend.destroyed == []
    assert result.orphan_count == 0
    assert await _ledger_rows(pool, [new_id]) == []


@pytest.mark.asyncio
async def test_fresh_row_without_a_container_is_deferred_not_closed(
    reconcile_env,
):
    env = reconcile_env
    pool = env["pool"]
    new_id = await env["insert_row"](
        status="creating",
        created_at=datetime.now(UTC) - timedelta(seconds=5),
    )

    result = await SandboxReconciler(FakeSandboxBackend([])).reconcile()

    assert new_id in result.deferred
    row = await pool.fetchrow(
        "SELECT status FROM sandboxes WHERE id = $1", UUID(new_id)
    )
    assert row["status"] == "creating"
    assert await _ledger_rows(pool, [new_id]) == []


# ---------------------------------------------------------------------------
# Concurrency: the advisory lock keeps two sweeps from fighting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_sweeps_do_not_double_close_or_double_destroy(
    reconcile_env,
):
    env = reconcile_env
    pool = env["pool"]
    stale_ids = [await env["insert_row"]() for _ in range(3)]
    orphan_id = str(uuid4())
    env["sandbox_ids"].append(orphan_id)

    backend = FakeSandboxBackend([_container(orphan_id)])
    reconcilers = [SandboxReconciler(backend), SandboxReconciler(backend)]

    results = await asyncio.gather(*(reconciler.reconcile() for reconciler in reconcilers))

    assert all(result.ok for result in results)
    # Exactly one unique ledger row per stale id (the table's unique key and the
    # conditional UPDATE both enforce this, and the lock keeps them from racing).
    ledger = await _ledger_rows(pool, stale_ids)
    assert sorted(row["sandbox_id"] for row in ledger) == sorted(stale_ids)
    assert all(row["duration_seconds"] == 0 for row in ledger)
    # The container was destroyed once, not once per sweep.
    assert backend.destroyed == [orphan_id]
    assert sum(result.orphan_count for result in results) == 1
