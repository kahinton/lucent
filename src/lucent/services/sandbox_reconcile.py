"""Reconcile the ``sandboxes`` table against the containers that really exist.

The database and the backend are two views of the same resources, and they drift:
a process killed between container creation and row insert leaves a container no
row describes, and a host restart (or a botched teardown) leaves a row whose
container is gone. Both drifts corrupt usage accounting in opposite directions:

* **A row with no container is a phantom.** Its ``status`` still says
  ready/running, so anything that derives an interval from ``created_at`` bills
  time that never happened. Closing it at **zero duration** is mandatory — the
  row must never become billable, however old it is.
* **A container with no row is real usage the database forgot.** It is destroyed
  (the default: simple, safe, and it frees capacity) and its real interval is
  recorded where the backend can prove one — Docker's container creation time.
  Silence there would hide genuine consumption.

Rows and containers that agree are left alone, and their ids are exposed as the
**confirmed-live** set. Admission (and every other reader that must count only
sandboxes that actually exist) should treat that set, not a status column, as
the truth about what is running.

Concurrency and failure behaviour
---------------------------------
* The sweep is serialised by a PostgreSQL advisory lock. A second process (the
  API server and the daemon both run it) either takes the lock or skips cleanly;
  every stale closure is additionally a conditional ``UPDATE`` keyed on the
  active statuses, so a row can never be closed twice.
* If the backend cannot be listed, **nothing is changed**. An unreachable Docker
  daemon must never look like "zero containers — close every row".
* Containers and rows younger than a short grace window are deferred rather than
  judged: they are most likely an in-flight ``create()`` whose row/container has
  not been written yet, and destroying or closing them would race that work.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Callable, Iterator
from uuid import UUID

from lucent.constants import SANDBOX_RECONCILE_LOCK_NAMESPACE
from lucent.db.pool import (
    clear_tenant_scope,
    current_tenant_scope,
    scoped_acquire,
    set_tenant_scope,
)
from lucent.db.resource_usage import ResourceUsageRepository
from lucent.logging import get_logger
from lucent.sandbox.models import SandboxInfo, SandboxStatus
from lucent.services.usage import record_sandbox_usage

if TYPE_CHECKING:  # pragma: no cover - typing only
    from lucent.sandbox.backend import SandboxBackend

logger = get_logger(__name__)

#: Statuses that claim a sandbox still holds (or is about to hold) resources.
ACTIVE_SANDBOX_STATUSES: tuple[str, ...] = ("creating", "ready", "running")

#: Backend states that mean the container can still be used or is still coming
#: up. ``STOPPED``/``FAILED`` containers exist but consume nothing, so their row
#: is reconciled like a row with no container at all (closed at zero duration).
_LIVE_CONTAINER_STATUSES = (SandboxStatus.CREATING, SandboxStatus.READY)

#: A row or container this young is probably a ``create()`` in flight; judging it
#: now could close a row whose container insert is a millisecond away.
IN_FLIGHT_GRACE_SECONDS = 60

#: Bound the backend listing so an unresponsive daemon cannot hang startup. On
#: timeout the sweep is treated exactly like an unreachable backend: no writes.
BACKEND_LIST_TIMEOUT_SECONDS = 30

_ACTIVE_ROWS_SQL = """
    SELECT id, name, status, container_id, organization_id, task_id, request_id,
           created_at, ready_at, stopped_at, destroyed_at, config
    FROM sandboxes
    WHERE status = ANY($1::text[])
"""

_CLOSE_STALE_SQL = """
    UPDATE sandboxes
    SET status = 'failed',
        error = $2,
        destroyed_at = $3,
        updated_at = NOW()
    WHERE id = $1
      AND status = ANY($4::text[])
    RETURNING id
"""

#: Process-wide result of the most recent successful sweep. ``None`` means no
#: sweep has completed in this process yet — callers must decide how to fail,
#: rather than reading an empty set as "nothing is running".
_last_confirmed_live: frozenset[str] | None = None


def confirmed_live_ids() -> frozenset[str] | None:
    """The last successfully observed confirmed-live sandbox id set.

    Returns ``None`` before this process's first successful reconciliation (or
    if every attempt has been skipped), so a caller that needs the set to be
    authoritative can distinguish "not yet known" from "nothing is live".
    """
    return _last_confirmed_live


@dataclass(frozen=True)
class ClosedStaleSandbox:
    """One active row with no live container behind it."""

    sandbox_id: str
    previous_status: str
    organization_id: str | None
    closed: bool


@dataclass(frozen=True)
class DestroyedOrphanContainer:
    """One live container with no active row behind it."""

    sandbox_id: str
    started_at: datetime
    ended_at: datetime
    #: True when ``started_at`` came from the backend's creation time, False
    #: when the interval is zero-length because no start could be recovered.
    start_recovered: bool
    usage_recorded: bool
    destroyed: bool


@dataclass(frozen=True)
class ReconcileResult:
    """Outcome of one sweep. Never raises for backend failure — it reports it."""

    ok: bool
    skipped_reason: str | None = None
    confirmed_live: tuple[str, ...] = ()
    stale: tuple[ClosedStaleSandbox, ...] = ()
    orphans: tuple[DestroyedOrphanContainer, ...] = ()
    deferred: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()

    @property
    def closed_count(self) -> int:
        return sum(1 for item in self.stale if item.closed)

    @property
    def orphan_count(self) -> int:
        return sum(1 for item in self.orphans if item.destroyed)

    def summary(self) -> str:
        return (
            f"ok={self.ok} confirmed_live={len(self.confirmed_live)} "
            f"stale_closed={self.closed_count} orphans_destroyed={self.orphan_count} "
            f"deferred={len(self.deferred)} failures={len(self.failures)}"
            + (f" skipped={self.skipped_reason}" if self.skipped_reason else "")
        )


class _RowConfig:
    """The subset of ``SandboxConfig`` the usage ledger reads, from a DB row."""

    def __init__(self, row: dict):
        config = row.get("config") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError:
                config = {}
        self.organization_id = row.get("organization_id")
        self.task_id = config.get("task_id") or row.get("task_id")
        self.request_id = config.get("request_id") or row.get("request_id")
        self.cpu_limit = config.get("cpu_limit")
        self.memory_limit = config.get("memory_limit")
        self.disk_limit = config.get("disk_limit")
        self.name = config.get("name") or row.get("name")
        # Attribution comes from the operational columns, matching the manager's
        # teardown view: a stale row still knows its owner and template.
        self.user_id = row.get("created_by")
        self.template_id = row.get("template_id")


@contextmanager
def _system_scope() -> Iterator[None]:
    """Temporarily bind system-infra context, restoring the previous scope.

    The reconciler writes unattributed ledger rows (an abandoned container has
    no tenant), which reach ``scoped_acquire`` without an organization. This is
    the same system-infra branch the manager's lifecycle bookkeeping uses; the
    previous scope is restored so a request that triggered a sweep is unchanged.
    """
    previous = current_tenant_scope()
    set_tenant_scope(role="system")
    try:
        yield
    finally:
        if previous is None:
            clear_tenant_scope()
        else:
            set_tenant_scope(
                user_id=previous.get("user_id"),
                organization_id=previous.get("organization_id"),
                role=previous.get("role", "member"),
            )


class SandboxReconciler:
    """One reusable reconciler bound to a backend.

    Kept as an object (rather than a bare function) because the confirmed-live
    set is stateful: it is the last *successful* observation and must not be
    erased by a failed or lock-skipped sweep.
    """

    def __init__(
        self,
        backend: SandboxBackend,
        *,
        pool_getter: Callable[[], object] | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self._backend = backend
        self._pool_getter = pool_getter
        self._clock = clock or (lambda: datetime.now(UTC))
        self._confirmed_live: frozenset[str] | None = None
        self._confirmed_live_rows: dict[str, dict] | None = None

    @property
    def confirmed_live_ids(self) -> frozenset[str] | None:
        return self._confirmed_live

    @property
    def confirmed_live_rows(self) -> dict[str, dict] | None:
        """The active DB rows behind :attr:`confirmed_live_ids`."""
        return self._confirmed_live_rows

    async def _pool(self):
        if self._pool_getter is not None:
            pool = self._pool_getter()
            if hasattr(pool, "__await__"):
                pool = await pool
            return pool
        from lucent.db import get_pool

        return await get_pool()

    async def reconcile(self) -> ReconcileResult:
        """Run one sweep. Safe to call repeatedly and concurrently."""
        # Backend first: if it cannot be listed we must not touch a single row.
        try:
            containers = await asyncio.wait_for(
                self._backend.list_all(), timeout=BACKEND_LIST_TIMEOUT_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 — unreachable backend is a skip
            logger.warning(
                "Sandbox reconciliation skipped: backend list_all failed; no rows "
                "were changed (previous confirmed-live set retained): %s",
                exc,
                exc_info=True,
            )
            return ReconcileResult(
                ok=False,
                skipped_reason=f"backend_unreachable: {exc}",
                confirmed_live=tuple(sorted(self._confirmed_live or ())),
            )

        live: dict[str, SandboxInfo] = {
            info.id: info
            for info in containers
            if info.status in _LIVE_CONTAINER_STATUSES
        }

        try:
            pool = await self._pool()
        except Exception as exc:  # noqa: BLE001 — no pool means no DB work
            logger.warning(
                "Sandbox reconciliation skipped: database pool unavailable: %s", exc
            )
            return ReconcileResult(
                ok=False,
                skipped_reason=f"database_unavailable: {exc}",
                confirmed_live=tuple(sorted(self._confirmed_live or ())),
            )

        with _system_scope():
            async with scoped_acquire(role="system") as conn:
                locked = await conn.fetchval(
                    "SELECT pg_try_advisory_lock($1)",
                    SANDBOX_RECONCILE_LOCK_NAMESPACE,
                )
                if not locked:
                    logger.info(
                        "Sandbox reconciliation skipped: another process holds the "
                        "reconcile lock"
                    )
                    return ReconcileResult(
                        ok=True,
                        skipped_reason="locked",
                        confirmed_live=tuple(sorted(self._confirmed_live or ())),
                    )
                try:
                    return await self._reconcile_locked(conn, pool, live)
                finally:
                    try:
                        await conn.execute(
                            "SELECT pg_advisory_unlock($1)",
                            SANDBOX_RECONCILE_LOCK_NAMESPACE,
                        )
                    except Exception:  # noqa: BLE001 — the connection release frees it
                        logger.warning(
                            "Failed to release the sandbox reconcile advisory lock",
                            exc_info=True,
                        )

    async def _reconcile_locked(
        self,
        conn,
        pool,
        live: dict[str, SandboxInfo],
    ) -> ReconcileResult:
        global _last_confirmed_live

        now = self._clock()
        rows = await conn.fetch(_ACTIVE_ROWS_SQL, list(ACTIVE_SANDBOX_STATUSES))
        active = {str(row["id"]): row for row in rows}

        confirmed = tuple(sorted(sid for sid in active if sid in live))

        stale: list[ClosedStaleSandbox] = []
        orphans: list[DestroyedOrphanContainer] = []
        deferred: list[str] = []
        failures: list[str] = []

        organization_names = await self._organization_names(
            conn, {row["organization_id"] for row in rows if row["organization_id"]}
        )

        for sandbox_id, row in active.items():
            if sandbox_id in live:
                continue
            if self._is_in_flight(row.get("created_at"), now):
                deferred.append(sandbox_id)
                continue
            stale.append(
                await self._close_stale(
                    conn, pool, row, now, organization_names, failures
                )
            )

        for sandbox_id, info in live.items():
            if sandbox_id in active:
                continue
            outcome = await self._destroy_orphan(
                pool, info, now, deferred, failures
            )
            if outcome is not None:
                orphans.append(outcome)

        self._confirmed_live = frozenset(confirmed)
        self._confirmed_live_rows = {
            sandbox_id: dict(active[sandbox_id]) for sandbox_id in confirmed
        }
        _last_confirmed_live = self._confirmed_live

        result = ReconcileResult(
            ok=True,
            confirmed_live=confirmed,
            stale=tuple(stale),
            orphans=tuple(orphans),
            deferred=tuple(deferred),
            failures=tuple(failures),
        )
        if result.closed_count or result.orphan_count or result.failures:
            logger.warning("Sandbox reconciliation: %s", result.summary())
        else:
            logger.debug("Sandbox reconciliation: %s", result.summary())
        return result

    async def _close_stale(
        self,
        conn,
        pool,
        row: dict,
        now: datetime,
        organization_names: dict[str, str],
        failures: list[str],
    ) -> ClosedStaleSandbox:
        sandbox_id = str(row["id"])
        previous_status = row["status"]
        organization_id = row["organization_id"]
        organization_id_str = str(organization_id) if organization_id else None

        if organization_id is not None:
            # Record the zero-length interval *before* flipping the row. If the
            # ledger write fails, the row stays active and is retried next
            # sweep — marking it failed first would let a later backfill bill
            # the phantom interval from created_at to destroyed_at.
            usage = await record_sandbox_usage(
                pool,
                sandbox_id=sandbox_id,
                config=_RowConfig(row),
                started_at=now,
                ended_at=now,
                outcome="failed",
                organization_name=organization_names.get(organization_id_str),
            )
            if usage is None:
                failures.append(f"usage_write_failed:{sandbox_id}")
                logger.warning(
                    "Could not record the zero-duration close for stale sandbox %s; "
                    "leaving the row active so it is retried",
                    sandbox_id[:12],
                )
                return ClosedStaleSandbox(
                    sandbox_id=sandbox_id,
                    previous_status=previous_status,
                    organization_id=organization_id_str,
                    closed=False,
                )

        message = (
            f"reconciled: no live container for status '{previous_status}'; "
            f"interval closed with zero duration at {now.isoformat()}"
        )
        closed_row = await conn.fetchrow(
            _CLOSE_STALE_SQL,
            UUID(sandbox_id),
            message,
            now,
            list(ACTIVE_SANDBOX_STATUSES),
        )
        closed = closed_row is not None
        if closed:
            logger.warning(
                "Closed stale sandbox %s (status=%s): no live container; recorded "
                "zero usage so it can never become billable",
                sandbox_id[:12],
                previous_status,
            )
        else:
            logger.info(
                "Stale sandbox %s was already closed by another process", sandbox_id[:12]
            )
        return ClosedStaleSandbox(
            sandbox_id=sandbox_id,
            previous_status=previous_status,
            organization_id=organization_id_str,
            closed=closed,
        )

    async def _destroy_orphan(
        self,
        pool,
        info: SandboxInfo,
        now: datetime,
        deferred: list[str],
        failures: list[str],
    ) -> DestroyedOrphanContainer | None:
        sandbox_id = info.id
        started_at = info.created_at
        if started_at is not None and started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)

        if started_at is None:
            # No recoverable start means we cannot tell an in-flight create from
            # a weeks-old leak. Destroying the wrong one costs a live sandbox;
            # leaving it and logging costs only noise. Fail safe.
            logger.warning(
                "Abandoned sandbox container %s has no active database row, but the "
                "backend reported no creation time; refusing to destroy it blindly",
                sandbox_id[:12],
            )
            failures.append(f"orphan_unknown_age:{sandbox_id}")
            return None

        if self._is_in_flight(started_at, now):
            deferred.append(sandbox_id)
            return None

        started_at = min(started_at, now)
        seconds = max(0, int((now - started_at).total_seconds()))

        # Record before destroying: a destroy that fails must still leave the
        # real consumption in the ledger, and a re-run cannot extend the
        # interval (the ledger's first close wins).
        usage_recorded = False
        try:
            await ResourceUsageRepository(pool).record_interval(
                organization_id=None,
                organization_name="",
                sandbox_id=sandbox_id,
                started_at=started_at,
                ended_at=now,
                source="unknown",
                outcome="destroyed",
            )
            usage_recorded = True
        except Exception as exc:  # noqa: BLE001 — destroy must still be attempted
            failures.append(f"orphan_usage_write_failed:{sandbox_id}")
            logger.warning(
                "Failed to record the usage interval for abandoned sandbox %s: %s",
                sandbox_id[:12],
                exc,
                exc_info=True,
            )

        logger.warning(
            "Destroying abandoned sandbox container %s: no active database row. "
            "Recording interval %s .. %s (%ds)%s",
            sandbox_id[:12],
            started_at.isoformat(),
            now.isoformat(),
            seconds,
            " recovered from container creation time",
        )

        destroyed = False
        try:
            await self._backend.destroy(sandbox_id)
            destroyed = True
        except Exception as exc:  # noqa: BLE001 — report, never abort the sweep
            failures.append(f"orphan_destroy_failed:{sandbox_id}")
            logger.warning(
                "Failed to destroy abandoned sandbox container %s: %s",
                sandbox_id[:12],
                exc,
                exc_info=True,
            )

        return DestroyedOrphanContainer(
            sandbox_id=sandbox_id,
            started_at=started_at,
            ended_at=now,
            start_recovered=True,
            usage_recorded=usage_recorded,
            destroyed=destroyed,
        )

    async def _organization_names(self, conn, organization_ids: set) -> dict[str, str]:
        if not organization_ids:
            return {}
        rows = await conn.fetch(
            "SELECT id, name FROM organizations WHERE id = ANY($1::uuid[])",
            list(organization_ids),
        )
        return {str(row["id"]): row["name"] for row in rows}

    @staticmethod
    def _is_in_flight(created_at: datetime | None, now: datetime) -> bool:
        if created_at is None:
            return False
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return (now - created_at).total_seconds() < IN_FLIGHT_GRACE_SECONDS
