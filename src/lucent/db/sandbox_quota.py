"""Sandbox compute-quota policies and monthly CPU-hour aggregations.

This module is the *storage* half of sandbox compute limits: the policy rows,
their principal assignments, the self-expiring grants, and the aggregations
over ``resource_usage_events`` that say how much of a monthly CPU-hour budget a
principal has spent. The decision logic lives in
:mod:`lucent.services.sandbox_quota`, which reads through this repository.

Design notes
------------
*The ledger is the source of truth for consumption.* ``resource_usage_events``
(154) already records one closed row per sandbox interval, stamped with
``organization_id``, ``started_at``, ``cpu_limit`` and ``duration_seconds``,
and 174 added the durable ``user_id`` attribution. Nothing here writes usage;
it only aggregates. A quota can therefore never disagree with the Usage report,
and no denormalized counter can drift as rows are written or a month rolls over.

*Nothing here is cached.* The service caches resolved policy definitions for a
few seconds because they change rarely; consumption is always read live so an
admission check can never approve against stale numbers. Every write method
notifies the service's cache through the ``on_change`` callback so an admin
edit takes effect on the next create rather than after the TTL.

The counting predicate
----------------------
The ledger has two row types (155): ``sandbox`` and ``managed_tool_run``. A
managed-tool invocation writes one of each for the **same container** — the
sandbox row carries the compute, the run row carries the invocation and
deliberately has ``cpu_limit IS NULL``. Summing both would bill every custom
tool execution twice. Task 0's recon confirmed the hazard live (171
invocations produced 342 rows this month) and recommended:

    compute / duration / CPU / memory  ->  WHERE resource_type = 'sandbox'
    invocation counts                  ->  WHERE resource_type = 'managed_tool_run'

:data:`COMPUTE_RESOURCE_TYPES` is that recommendation in one place. Every query
in this module that sums compute derives its predicate from it, so the rule is
auditable and cannot drift between the month aggregate and the consumption
report.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, Iterable
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from lucent.db.pool import scoped_acquire

logger = logging.getLogger(__name__)

PRINCIPAL_ORG = "org"
PRINCIPAL_USER = "user"
PRINCIPAL_TYPES = (PRINCIPAL_ORG, PRINCIPAL_USER)

SCOPE_GLOBAL = "global"
SCOPE_INDIVIDUAL = "individual"
SCOPE_MODES = (SCOPE_GLOBAL, SCOPE_INDIVIDUAL)

ENFORCEMENT_OFF = "off"
ENFORCEMENT_WARN = "warn"
ENFORCEMENT_BLOCK_NEW = "block_new"
ENFORCEMENT_HARD = "hard"
ENFORCEMENT_MODES = (
    ENFORCEMENT_OFF,
    ENFORCEMENT_WARN,
    ENFORCEMENT_BLOCK_NEW,
    ENFORCEMENT_HARD,
)

#: The resource types that carry compute in ``resource_usage_events``.
#:
#: This is intentionally a one-element tuple, not "all row types": a
#: ``managed_tool_run`` row describes the same container as its own ``sandbox``
#: row and has no ``cpu_limit`` by schema constraint, so including it would
#: double-bill tool executions. Task 0's recon (2026-12-02) proved 171 tool
#: invocations wrote 342 ledger rows this month; the double-count is real iff
#: the aggregate ignores this distinction. Invocation counts use
#: ``managed_tool_run`` separately and never contribute here.
#:
#: Keep this the *only* place the choice is made. ``_COMPUTE_TYPE_PREDICATE``
#: is built from it below and interpolated into every compute aggregate.
COMPUTE_RESOURCE_TYPES: tuple[str, ...] = ("sandbox",)

# Safe to interpolate: the values are module constants, never user input.
_COMPUTE_TYPE_PREDICATE = "resource_type IN (" + ", ".join(
    f"'{resource_type}'" for resource_type in COMPUTE_RESOURCE_TYPES
) + ")"


def _uuid(value: Any) -> UUID | None:
    if value is None or value == "":
        return None
    return UUID(str(value))


def validate_month_timezone(month_timezone: str | None) -> ZoneInfo:
    """Resolve a policy's month boundary name, or raise ``ValueError``.

    The database only guarantees the string is non-empty (175). Validating here
    keeps an unknown tzdata name from turning a request into a 500 at the
    database layer; the API boundary can catch ``ValueError`` and reject it.
    """
    name = (month_timezone or "").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown month timezone: {month_timezone!r}") from exc


def month_window(now: datetime, month_timezone: str | None = None) -> tuple[datetime, datetime]:
    """UTC start and exclusive end of the calendar month containing ``now``.

    This mirrors the SQL expression used by :meth:`SandboxQuotaRepository.
    usage_for_month` — ``date_trunc('month', now() AT TIME ZONE tz) AT TIME
    ZONE tz`` — in Python, for computing ``resets_at`` and for tests that pin
    the boundary without a database.

    A run is charged to the month its ``started_at`` falls in, and the whole
    interval is summed: an interval that starts at 23:59 on the last day is
    entirely this month's usage even though it ends after the boundary. The
    ledger is one row per sandbox (first close wins); splitting it would break
    that invariant.
    """
    zone = validate_month_timezone(month_timezone)
    local = (now if now.tzinfo else now.replace(tzinfo=UTC)).astimezone(zone)
    start_local = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start_local.month == 12:
        end_local = start_local.replace(year=start_local.year + 1, month=1)
    else:
        end_local = start_local.replace(month=start_local.month + 1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def run_in_month(started_at: datetime, now: datetime, month_timezone: str | None = None) -> bool:
    """Whether a ledger row starting at ``started_at`` counts toward ``now``'s month."""
    start, end = month_window(now, month_timezone)
    moment = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
    return start <= moment < end


@dataclass(frozen=True, slots=True)
class SandboxQuotaPolicy:
    """One monthly CPU-hour budget definition."""

    id: str
    organization_id: str
    scope_mode: str
    monthly_cpu_hours_limit: float
    enforcement_mode: str
    warn_percent: int | None
    month_timezone: str
    enabled: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "organization_id": self.organization_id,
            "scope_mode": self.scope_mode,
            "monthly_cpu_hours_limit": self.monthly_cpu_hours_limit,
            "enforcement_mode": self.enforcement_mode,
            "warn_percent": self.warn_percent,
            "month_timezone": self.month_timezone,
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class QuotaAssignment:
    """One binding of a policy to an org or a user."""

    id: str
    policy_id: str
    principal_type: str
    principal_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "policy_id": self.policy_id,
            "principal_type": self.principal_type,
            "principal_id": self.principal_id,
        }


@dataclass(frozen=True, slots=True)
class ResolvedPolicy:
    """A policy plus the assignments that made it applicable to this caller."""

    policy: SandboxQuotaPolicy
    matched_assignments: tuple[QuotaAssignment, ...] = ()


@dataclass(frozen=True, slots=True)
class SandboxUsage:
    """Consumption inside one calendar month, in the units quotas are set in."""

    cpu_seconds: float = 0.0
    cpu_hours: float = 0.0
    duration_seconds: int = 0
    intervals: int = 0
    month_start: datetime | None = None
    resets_at: datetime | None = None

    @property
    def sandbox_hours(self) -> float:
        """Wall-clock sandbox hours (not CPU-hours), for the usage report."""
        return self.duration_seconds / 3600.0


def _policy_from_row(row: Any) -> SandboxQuotaPolicy:
    return SandboxQuotaPolicy(
        id=str(row["id"]),
        organization_id=str(row["organization_id"]),
        scope_mode=str(row["scope_mode"]),
        monthly_cpu_hours_limit=float(row["monthly_cpu_hours_limit"]),
        enforcement_mode=str(row["enforcement_mode"]),
        warn_percent=int(row["warn_percent"]) if row["warn_percent"] is not None else None,
        month_timezone=str(row["month_timezone"]),
        enabled=bool(row["enabled"]),
    )


class SandboxQuotaRepository:
    """Policy/assignment/grant writes and monthly usage reads."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self.pool = pool
        self._on_change = on_change

    # ── cache plumbing ─────────────────────────────────────────────────────

    def _invalidate(self, organization_id: Any) -> None:
        """Tell the service its cached definitions for this org are stale.

        The callback is best-effort: a cache miss must never turn a successful
        admin write into an error, and the TTL is the backstop. When this
        repository was constructed without a callback (e.g. directly by an
        admin surface), fall back to the process-wide service's cache so a
        write still takes effect on the next create.
        """
        try:
            if self._on_change is not None:
                self._on_change(str(organization_id))
                return
            from lucent.services.sandbox_quota import invalidate_sandbox_limit_cache

            invalidate_sandbox_limit_cache(str(organization_id))
        except Exception:  # noqa: BLE001 — invalidation is not part of the write
            logger.debug("Sandbox quota cache invalidation failed", exc_info=True)

    # ── resolution ─────────────────────────────────────────────────────────

    async def has_policies(self, organization_id: str | UUID) -> bool:
        """Whether this organization has any enabled policy at all.

        The cheap gate the admission path calls first. With no rows (the
        default install) this is the only query the feature ever runs, and the
        service caches even that for the TTL.
        """
        async with scoped_acquire(organization_id=organization_id) as conn:
            return bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM sandbox_quota_policies
                        WHERE organization_id = $1 AND enabled
                    )
                    """,
                    _uuid(organization_id),
                )
            )

    async def has_user_scoped_policies(self, organization_id: str | UUID) -> bool:
        """Whether this organization meters individuals, not just the org pool.

        True when an enabled policy is ``scope_mode='individual'`` or is
        assigned to a specific user. Attribution gaps matter only in that case:
        an unattributable interval still counts toward an org-wide pool, but it
        escapes every member's individual cap. Callers use this to warn rather
        than to invent a user id.
        """
        async with scoped_acquire(organization_id=organization_id) as conn:
            return bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM sandbox_quota_policies p
                        WHERE p.organization_id = $1
                          AND p.enabled
                          AND (
                              p.scope_mode = 'individual'
                              OR EXISTS (
                                  SELECT 1 FROM sandbox_quota_assignments a
                                  WHERE a.policy_id = p.id
                                    AND a.principal_type = 'user'
                              )
                          )
                    )
                    """,
                    _uuid(organization_id),
                )
            )

    async def resolve_policies(
        self,
        organization_id: str | UUID,
        user_id: str | UUID | None,
    ) -> list[ResolvedPolicy]:
        """Every enabled policy that applies to this org and/or this user.

        One query covers both dimensions: a policy applies when it is assigned
        to the whole organization (``principal_type='org'``) or to this user
        (``principal_type='user'`` with a matching id). Assignments are joined
        to enabled policies only.

        ``scope_mode`` does not filter here — it changes how usage is pooled
        (see :meth:`usage_for_month`), not whether a bound applies. A
        ``global`` org policy and an ``individual`` per-user sub-cap can both
        apply at once, and the service takes the tightest.
        """
        async with scoped_acquire(organization_id=organization_id) as conn:
            rows = await conn.fetch(
                """
                SELECT p.*,
                       a.id AS assignment_id,
                       a.principal_type,
                       a.principal_id
                FROM sandbox_quota_policies p
                JOIN sandbox_quota_assignments a ON a.policy_id = p.id
                WHERE p.organization_id = $1
                  AND p.enabled
                  AND (
                        a.principal_type = 'org'
                     OR (a.principal_type = 'user' AND a.principal_id = $2)
                  )
                ORDER BY p.id, a.id
                """,
                _uuid(organization_id),
                _uuid(user_id),
            )
        resolved: dict[str, ResolvedPolicy] = {}
        for row in rows:
            policy = _policy_from_row(row)
            assignment = QuotaAssignment(
                id=str(row["assignment_id"]),
                policy_id=policy.id,
                principal_type=str(row["principal_type"]),
                principal_id=str(row["principal_id"]) if row["principal_id"] else None,
            )
            existing = resolved.get(policy.id)
            if existing is None:
                resolved[policy.id] = ResolvedPolicy(
                    policy=policy, matched_assignments=(assignment,)
                )
            else:
                resolved[policy.id] = ResolvedPolicy(
                    policy=policy,
                    matched_assignments=(*existing.matched_assignments, assignment),
                )
        return list(resolved.values())

    # ── usage ──────────────────────────────────────────────────────────────

    async def usage_for_month(
        self,
        organization_id: str | UUID,
        user_id: str | UUID | None,
        scope_mode: str,
        month_timezone: str | None,
    ) -> SandboxUsage:
        """Closed-ledger consumption in the current calendar month.

        The window is the policy's month in its own timezone: lower bound
        inclusive at ``date_trunc('month', now() AT TIME ZONE tz) AT TIME
        ZONE tz``, upper bound exclusive at the next month. Filtering on
        ``started_at`` means an interval that begins before the boundary and
        ends after it is charged wholly to the month it started in.

        ``individual`` scopes the sum to ``user_id`` (one pool per person);
        ``global`` sums the whole organization (one shared pool). An
        unattributed ledger row (``user_id IS NULL``) still counts toward the
        org-wide pool — migration 174's "cause no longer knowable" rows are not
        zero usage.
        """
        zone = validate_month_timezone(month_timezone)
        # Resolve the name once so an invalid zone fails before the query.
        month_timezone = str(zone.key)

        params: list[Any] = [_uuid(organization_id), month_timezone]
        user_clause = ""
        if scope_mode == SCOPE_INDIVIDUAL and user_id:
            params.append(_uuid(user_id))
            user_clause = f"AND user_id = ${len(params)}"

        query = f"""
            SELECT COUNT(*) AS intervals,
                   COALESCE(SUM(duration_seconds), 0) AS duration_seconds,
                   COALESCE(SUM(cpu_limit * duration_seconds), 0) AS cpu_seconds,
                   COALESCE(SUM(cpu_limit * duration_seconds) / 3600.0, 0) AS cpu_hours,
                   date_trunc('month', (NOW() AT TIME ZONE $2)) AT TIME ZONE $2
                       AS month_start,
                   (date_trunc('month', (NOW() AT TIME ZONE $2))
                        + interval '1 month') AT TIME ZONE $2 AS resets_at
            FROM resource_usage_events
            WHERE organization_id = $1
              AND started_at >= date_trunc('month', (NOW() AT TIME ZONE $2))
                                    AT TIME ZONE $2
              AND started_at < (date_trunc('month', (NOW() AT TIME ZONE $2))
                                    + interval '1 month') AT TIME ZONE $2
              AND {_COMPUTE_TYPE_PREDICATE}
              {user_clause}
        """
        async with scoped_acquire(organization_id=organization_id) as conn:
            row = await conn.fetchrow(query, *params)
        if not row:
            return SandboxUsage()
        return SandboxUsage(
            cpu_seconds=float(row["cpu_seconds"] or 0),
            cpu_hours=float(row["cpu_hours"] or 0),
            duration_seconds=int(row["duration_seconds"] or 0),
            intervals=int(row["intervals"] or 0),
            month_start=row["month_start"],
            resets_at=row["resets_at"],
        )

    async def live_sandbox_accrual(
        self,
        organization_id: str | UUID,
        sandbox_ids: Iterable[str | UUID] | None,
        *,
        user_id: str | UUID | None = None,
        now: datetime | None = None,
    ) -> float:
        """CPU-hours accrued by confirmed-live sandboxes since they started.

        The caller passes the **confirmed-live** set: this method does not
        trust ``sandboxes.status`` at all. Until the reconciliation sweep
        exists, the service takes the set explicitly rather than inferring it
        from a ``ready`` row (stale rows are a known defect — task 0 found 24
        container-less ``ready`` rows).

        The start is ``ready_at`` (the moment compute begins) falling back to
        ``created_at``. ``cpu_limit`` lives on the sandbox config JSON, which
        is how every other usage path reads it. A sandbox with no recorded
        limit contributes nothing, matching the ledger's "unknown reservation
        is not chargeable" rule.

        ``user_id`` scopes the accrual to one person's sandboxes for an
        ``individual`` policy; ``None`` means every sandbox in the org.
        """
        ids = [_uuid(sandbox_id) for sandbox_id in (sandbox_ids or []) if sandbox_id]
        if not ids:
            return 0.0
        at = now or datetime.now(UTC)

        params: list[Any] = [_uuid(organization_id), ids, at]
        user_clause = ""
        if user_id:
            params.append(_uuid(user_id))
            user_clause = f"AND created_by = ${len(params)}"

        query = f"""
            SELECT COALESCE(
                       SUM(
                           GREATEST(EXTRACT(EPOCH FROM ($3::timestamptz
                               - COALESCE(ready_at, created_at))), 0)
                           * CASE WHEN jsonb_typeof(config->'cpu_limit') = 'number'
                                  THEN (config->>'cpu_limit')::numeric
                             END
                       ) / 3600.0,
                       0
                   ) AS cpu_hours
            FROM sandboxes
            WHERE organization_id = $1
              AND id = ANY($2::uuid[])
              {user_clause}
        """
        async with scoped_acquire(organization_id=organization_id) as conn:
            value = await conn.fetchval(query, *params)
        return float(value or 0)

    async def active_grants_total(
        self,
        organization_id: str | UUID,
        at: datetime | None = None,
    ) -> float:
        """Sum of unexpired CPU-hour grants for this organization.

        A grant expires on its own; passing ``at`` makes the predicate testable
        and lets a caller evaluate a future instant (the sweep's "what will the
        ceiling be at reset" question).
        """
        moment = at or datetime.now(UTC)
        async with scoped_acquire(organization_id=organization_id) as conn:
            value = await conn.fetchval(
                """
                SELECT COALESCE(SUM(cpu_hours), 0)
                FROM sandbox_quota_grants
                WHERE organization_id = $1 AND expires_at > $2
                """,
                _uuid(organization_id),
                moment,
            )
        return float(value or 0)

    async def list_assignments(
        self,
        organization_id: str | UUID,
        *,
        policy_id: str | UUID | None = None,
    ) -> list[dict[str, Any]]:
        """Every assignment in this organization, optionally for one policy.

        The admin page renders assignments next to the policy that owns them;
        the join to ``sandbox_quota_policies`` is what keeps the result
        organization-scoped even though assignments carry no org column.
        """
        params: list[Any] = [_uuid(organization_id)]
        clause = ""
        if policy_id is not None:
            params.append(_uuid(policy_id))
            clause = f"AND a.policy_id = ${len(params)}"
        async with scoped_acquire(organization_id=organization_id) as conn:
            rows = await conn.fetch(
                f"""
                SELECT a.id, a.policy_id, a.principal_type, a.principal_id
                FROM sandbox_quota_assignments a
                JOIN sandbox_quota_policies p ON p.id = a.policy_id
                WHERE p.organization_id = $1 {clause}
                ORDER BY a.principal_type, a.principal_id NULLS FIRST
                """,
                *params,
            )
        return [dict(row) for row in rows]

    async def list_grants(
        self,
        organization_id: str | UUID,
        *,
        at: datetime | None = None,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Grants for this organization, soonest expiry first.

        ``active_only`` (the default) lists the unexpired grants that raise the
        current ceiling; passing ``False`` includes expired history.
        """
        moment = at or datetime.now(UTC)
        params: list[Any] = [_uuid(organization_id)]
        clause = ""
        if active_only:
            params.append(moment)
            clause = f"AND expires_at > ${len(params)}"
        async with scoped_acquire(organization_id=organization_id) as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, organization_id, cpu_hours, expires_at, reason,
                       created_by, created_at
                FROM sandbox_quota_grants
                WHERE organization_id = $1 {clause}
                ORDER BY expires_at
                """,
                *params,
            )
        return [dict(row) for row in rows]

    # ── reporting ──────────────────────────────────────────────────────────

    async def consumption_report(
        self,
        organization_id: str | UUID,
        user_id: str | UUID | None,
    ) -> dict[str, Any]:
        """This caller's consumption against every applicable policy.

        Computed on demand from the ledger, never from a maintained counter.
        The top-level figures describe the **tightest** applicable policy —
        the budget that will be hit first — with unexpired grants folded into
        ``limit``. ``policies`` carries every applicable budget so the admin
        page can show why the effective one is effective.

        ``used`` is CPU-hours (the quota unit). ``sandbox_hours`` is wall-clock
        sandbox hours, which is a different and also useful number; it is not
        what the limit is measured in.
        """
        resolved = await self.resolve_policies(organization_id, user_id)
        grants = await self.active_grants_total(organization_id)
        if not resolved:
            return {
                "used": 0.0,
                "limit": None,
                "percent": None,
                "resets_at": None,
                "intervals": 0,
                "sandbox_hours": 0.0,
                "grants_cpu_hours": grants,
                "policies": [],
            }

        per_policy: list[dict[str, Any]] = []
        usage_by_id: dict[str, SandboxUsage] = {}
        for entry in resolved:
            policy = entry.policy
            usage = await self.usage_for_month(
                organization_id,
                user_id if policy.scope_mode == SCOPE_INDIVIDUAL else None,
                policy.scope_mode,
                policy.month_timezone,
            )
            usage_by_id[policy.id] = usage
            effective_limit = policy.monthly_cpu_hours_limit + grants
            per_policy.append(
                {
                    "policy_id": policy.id,
                    "scope_mode": policy.scope_mode,
                    "month_timezone": policy.month_timezone,
                    "enforcement_mode": policy.enforcement_mode,
                    "used": usage.cpu_hours,
                    "limit": policy.monthly_cpu_hours_limit,
                    "effective_limit": effective_limit,
                    "percent": _percent(usage.cpu_hours, effective_limit),
                    "resets_at": usage.resets_at,
                    "intervals": usage.intervals,
                    "sandbox_hours": usage.sandbox_hours,
                    "matched_assignments": [
                        assignment.as_dict() for assignment in entry.matched_assignments
                    ],
                }
            )

        tightest = min(resolved, key=lambda entry: entry.policy.monthly_cpu_hours_limit)
        tightest_usage = usage_by_id[tightest.policy.id]
        effective_limit = tightest.policy.monthly_cpu_hours_limit + grants
        return {
            "used": tightest_usage.cpu_hours,
            "limit": effective_limit,
            "percent": _percent(tightest_usage.cpu_hours, effective_limit),
            "resets_at": tightest_usage.resets_at,
            "intervals": tightest_usage.intervals,
            "sandbox_hours": tightest_usage.sandbox_hours,
            "grants_cpu_hours": grants,
            "policies": per_policy,
        }

    # ── writes ─────────────────────────────────────────────────────────────

    async def create_policy(
        self,
        organization_id: str | UUID,
        *,
        monthly_cpu_hours_limit: float,
        scope_mode: str = SCOPE_GLOBAL,
        enforcement_mode: str = ENFORCEMENT_BLOCK_NEW,
        warn_percent: int | None = None,
        month_timezone: str = "UTC",
        enabled: bool = True,
    ) -> dict[str, Any]:
        if scope_mode not in SCOPE_MODES:
            raise ValueError(f"Unknown scope_mode: {scope_mode!r}")
        if enforcement_mode not in ENFORCEMENT_MODES:
            raise ValueError(f"Unknown enforcement_mode: {enforcement_mode!r}")
        validate_month_timezone(month_timezone)
        async with scoped_acquire(organization_id=organization_id) as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO sandbox_quota_policies (
                    organization_id, scope_mode, monthly_cpu_hours_limit,
                    enforcement_mode, warn_percent, month_timezone, enabled
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                RETURNING *
                """,
                _uuid(organization_id),
                scope_mode,
                monthly_cpu_hours_limit,
                enforcement_mode,
                warn_percent,
                month_timezone,
                enabled,
            )
        self._invalidate(organization_id)
        return {**_policy_from_row(row).as_dict(), "created_at": row["created_at"]}

    async def update_policy(
        self,
        policy_id: str | UUID,
        *,
        organization_id: str | UUID,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Update an allowlisted set of policy columns.

        Explicit allowlist rather than a blanket ``**kwargs`` → SQL mapping:
        this is fed from a form handler, and a request body must not be able to
        set a column the UI never offers.
        """
        allowed = {
            "scope_mode",
            "monthly_cpu_hours_limit",
            "enforcement_mode",
            "warn_percent",
            "month_timezone",
            "enabled",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if "scope_mode" in updates and updates["scope_mode"] not in SCOPE_MODES:
            raise ValueError(f"Unknown scope_mode: {updates['scope_mode']!r}")
        if (
            "enforcement_mode" in updates
            and updates["enforcement_mode"] not in ENFORCEMENT_MODES
        ):
            raise ValueError(
                f"Unknown enforcement_mode: {updates['enforcement_mode']!r}"
            )
        if "month_timezone" in updates:
            validate_month_timezone(updates["month_timezone"])
        if not updates:
            policy = await self.get_policy(policy_id, organization_id=organization_id)
            return policy

        params: list[Any] = [_uuid(policy_id), _uuid(organization_id)]
        assignments: list[str] = []
        for column, value in updates.items():
            params.append(value)
            assignments.append(f"{column} = ${len(params)}")
        async with scoped_acquire(organization_id=organization_id) as conn:
            row = await conn.fetchrow(
                f"""
                UPDATE sandbox_quota_policies
                SET {', '.join(assignments)}, updated_at = NOW()
                WHERE id = $1 AND organization_id = $2
                RETURNING *
                """,
                *params,
            )
        if not row:
            return None
        self._invalidate(organization_id)
        return {**_policy_from_row(row).as_dict(), "created_at": row["created_at"]}

    async def get_policy(
        self,
        policy_id: str | UUID,
        *,
        organization_id: str | UUID,
    ) -> dict[str, Any] | None:
        async with scoped_acquire(organization_id=organization_id) as conn:
            row = await conn.fetchrow(
                """
                SELECT * FROM sandbox_quota_policies
                WHERE id = $1 AND organization_id = $2
                """,
                _uuid(policy_id),
                _uuid(organization_id),
            )
        if not row:
            return None
        return {**_policy_from_row(row).as_dict(), "created_at": row["created_at"]}

    async def list_policies(
        self,
        organization_id: str | UUID,
        *,
        include_disabled: bool = True,
    ) -> list[dict[str, Any]]:
        clause = "" if include_disabled else "AND enabled"
        async with scoped_acquire(organization_id=organization_id) as conn:
            rows = await conn.fetch(
                f"""
                SELECT * FROM sandbox_quota_policies
                WHERE organization_id = $1 {clause}
                ORDER BY created_at
                """,
                _uuid(organization_id),
            )
        return [
            {**_policy_from_row(row).as_dict(), "created_at": row["created_at"]}
            for row in rows
        ]

    async def delete_policy(
        self,
        policy_id: str | UUID,
        *,
        organization_id: str | UUID,
    ) -> bool:
        async with scoped_acquire(organization_id=organization_id) as conn:
            result = await conn.execute(
                "DELETE FROM sandbox_quota_policies WHERE id = $1 AND organization_id = $2",
                _uuid(policy_id),
                _uuid(organization_id),
            )
        deleted = result.endswith(" 1")
        if deleted:
            self._invalidate(organization_id)
        return deleted

    async def assign(
        self,
        policy_id: str | UUID,
        *,
        organization_id: str | UUID,
        principal_type: str,
        principal_id: str | UUID | None = None,
    ) -> dict[str, Any]:
        """Idempotently bind a policy to an org or user principal.

        ``ON CONFLICT DO NOTHING`` makes a double submit a no-op; the existing
        row is returned so the caller can report success either way.
        """
        if principal_type not in PRINCIPAL_TYPES:
            raise ValueError(f"Unknown principal_type: {principal_type!r}")
        principal = None if principal_type == PRINCIPAL_ORG else _uuid(principal_id)
        if principal_type == PRINCIPAL_USER and principal is None:
            raise ValueError("A user assignment requires principal_id")
        async with scoped_acquire(organization_id=organization_id) as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO sandbox_quota_assignments (
                    policy_id, principal_type, principal_id
                ) VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                RETURNING id, policy_id, principal_type, principal_id
                """,
                _uuid(policy_id),
                principal_type,
                principal,
            )
            if row is None:
                row = await conn.fetchrow(
                    """
                    SELECT id, policy_id, principal_type, principal_id
                    FROM sandbox_quota_assignments
                    WHERE policy_id = $1 AND principal_type = $2
                      AND COALESCE(principal_id, '00000000-0000-0000-0000-000000000000'::uuid)
                          = COALESCE($3::uuid, '00000000-0000-0000-0000-000000000000'::uuid)
                    """,
                    _uuid(policy_id),
                    principal_type,
                    principal,
                )
        self._invalidate(organization_id)
        return dict(row) if row else {}

    async def unassign(
        self,
        assignment_id: str | UUID,
        *,
        organization_id: str | UUID,
    ) -> bool:
        async with scoped_acquire(organization_id=organization_id) as conn:
            result = await conn.execute(
                """
                DELETE FROM sandbox_quota_assignments a
                USING sandbox_quota_policies p
                WHERE a.id = $1 AND a.policy_id = p.id AND p.organization_id = $2
                """,
                _uuid(assignment_id),
                _uuid(organization_id),
            )
        deleted = result.endswith(" 1")
        if deleted:
            self._invalidate(organization_id)
        return deleted

    async def create_grant(
        self,
        organization_id: str | UUID,
        *,
        cpu_hours: float,
        expires_at: datetime,
        reason: str | None = None,
        created_by: str | UUID | None = None,
    ) -> dict[str, Any]:
        if float(cpu_hours) <= 0:
            raise ValueError("A grant must be strictly positive CPU-hours")
        async with scoped_acquire(organization_id=organization_id) as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO sandbox_quota_grants (
                    organization_id, cpu_hours, expires_at, reason, created_by
                ) VALUES ($1, $2, $3, $4, $5)
                RETURNING id, organization_id, cpu_hours, expires_at, reason,
                          created_by, created_at
                """,
                _uuid(organization_id),
                cpu_hours,
                expires_at,
                reason,
                _uuid(created_by),
            )
        self._invalidate(organization_id)
        return dict(row)


def _percent(used: float, limit: float | None) -> float | None:
    if limit is None:
        return None
    if limit <= 0:
        return 100.0
    return round((used / limit) * 100.0, 3)


__all__ = [
    "COMPUTE_RESOURCE_TYPES",
    "ENFORCEMENT_BLOCK_NEW",
    "ENFORCEMENT_HARD",
    "ENFORCEMENT_MODES",
    "ENFORCEMENT_OFF",
    "ENFORCEMENT_WARN",
    "PRINCIPAL_ORG",
    "PRINCIPAL_TYPES",
    "PRINCIPAL_USER",
    "QuotaAssignment",
    "ResolvedPolicy",
    "SCOPE_GLOBAL",
    "SCOPE_INDIVIDUAL",
    "SCOPE_MODES",
    "SandboxQuotaPolicy",
    "SandboxQuotaRepository",
    "SandboxUsage",
    "month_window",
    "run_in_month",
    "validate_month_timezone",
]
