"""Admission decisions for monthly sandbox compute limits.

Every path that creates a sandbox — an agent task, a script task, a web or API
launch, a managed-tool runtime, a sequence-task reuse — will eventually ask
this module whether it may proceed. The rules live in
``sandbox_quota_policies`` (175); consumption is read live from the
``resource_usage_events`` ledger by :class:`SandboxQuotaRepository`. This
module only decides.

What counts toward the month
-----------------------------
Two things, and nothing else:

1. **Closed intervals in the ledger.** Every sandbox that has ended wrote one
   row; ``usage_for_month`` sums those that started inside the calendar month
   (the whole interval is charged to its start month).
2. **Accrual on running sandboxes.** A live sandbox has no ledger row yet, so
   its ``(now - start) * cpu_limit`` is added explicitly. The caller supplies
   the **confirmed-live** sandbox ids; this service deliberately does **not**
   trust ``sandboxes.status = 'ready'`` (task 0 found 24 container-less ready
   rows), because the reconciliation sweep that proves liveness does not exist
   yet. Until it does, passing the set explicitly is the honest interface.

Effective limit and enforcement
-------------------------------
The tightest applicable policy governs, with unexpired grants added:
``min(monthly_cpu_hours_limit) + SUM(active grants)``. At or over that limit,
the policy's enforcement mode decides: ``off`` and ``warn`` allow, ``warn``
logs, and ``block_new``/``hard`` refuse new creates (running sandboxes finish).
``hard``'s ability to destroy running sandboxes belongs to the sweep, not here.

Failure policy
--------------
Admission is **fail-open by default**: a database or settings error during the
check logs loudly and allows the create. Losing work because a quota lookup had
a bad second is worse than briefly exceeding a soft budget. An operator who
prefers the opposite sets ``sandbox_limits.fail_closed``; then a lookup failure
refuses the create instead.

Caching
-------
Policy definitions (resolved per organization and user) and the "does this org
have any policy" negative are cached for ``sandbox_limits.cache_ttl_seconds``.
Consumption is never cached. Every repository write invalidates the cache, so
an admin edit is visible on the next create rather than after the TTL.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from lucent.db.sandbox_quota import (
    ENFORCEMENT_BLOCK_NEW,
    ENFORCEMENT_HARD,
    ENFORCEMENT_OFF,
    ENFORCEMENT_WARN,
    SCOPE_INDIVIDUAL,
    ResolvedPolicy,
    SandboxQuotaRepository,
    SandboxUsage,
)

logger = logging.getLogger(__name__)

_DEFAULT_ENFORCEMENT_MODE = ENFORCEMENT_BLOCK_NEW
_DEFAULT_MONTH_TIMEZONE = "UTC"


class SandboxQuotaExceeded(Exception):
    """A new sandbox cannot be created without exceeding the compute budget.

    Carries every figure a caller needs to render a legible refusal without
    re-reading the policy: month-to-date usage, the effective ceiling (after
    grants), the scope that is exhausted (the organization or a named user),
    the enforcement mode that refused, and the instant the budget resets.
    """

    code = "sandbox_limit_exceeded"

    def __init__(
        self,
        *,
        used_cpu_hours: float,
        limit_cpu_hours: float | None,
        scope: str,
        mode: str,
        resets_at: datetime | None,
        organization_id: str | None = None,
        user_id: str | None = None,
        policy_id: str | None = None,
        message: str | None = None,
    ) -> None:
        self.used_cpu_hours = float(used_cpu_hours)
        self.limit_cpu_hours = (
            float(limit_cpu_hours) if limit_cpu_hours is not None else None
        )
        self.scope = scope
        self.mode = mode
        self.resets_at = resets_at
        self.organization_id = organization_id
        self.user_id = user_id
        self.policy_id = policy_id
        self._message = message
        super().__init__(self.message)

    @property
    def resets_at_iso(self) -> str | None:
        """The reset instant as an ISO-8601 string (UTC rendered with ``Z``)."""
        return _format_reset_instant(self.resets_at)

    @property
    def message(self) -> str:
        if self._message:
            return self._message
        resets_text = self.resets_at_iso or "the next month boundary"
        if self.limit_cpu_hours is None:
            return (
                "Sandbox compute limit could not be checked and "
                "sandbox_limits.fail_closed is enabled"
            )
        return (
            f"Sandbox compute limit reached: {self.used_cpu_hours:.1f} of "
            f"{self.limit_cpu_hours:.1f} CPU-hours used this month; "
            f"resets {resets_text}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "used_cpu_hours": self.used_cpu_hours,
            "limit_cpu_hours": self.limit_cpu_hours,
            "scope": self.scope,
            "mode": self.mode,
            "resets_at": self.resets_at_iso,
            "organization_id": self.organization_id,
            "user_id": self.user_id,
            "policy_id": self.policy_id,
        }


def _format_reset_instant(value: datetime | None) -> str | None:
    """Render a reset instant, using ``Z`` for UTC to match the documented text."""
    if value is None:
        return None
    if value.tzinfo is not None:
        offset = value.utcoffset()
        if offset is not None and offset == timedelta(0):
            return value.replace(tzinfo=None).isoformat() + "Z"
    return value.isoformat()


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    """The answer to "may this organization/user create a sandbox now?".

    ``used`` and ``limit`` are CPU-hours for the current calendar month;
    ``limit`` is ``None`` only when no policy constrains the caller (which the
    service reports as allowed). ``mode`` is the enforcement mode that was in
    effect for the decision. ``resets_at`` is the instant the month rolls over
    in the governing policy's timezone.
    """

    used: float
    limit: float | None
    mode: str
    resets_at: datetime | None
    allowed: bool
    reason: str
    percent: float | None = None
    requested_cpu_limit: float = 0.0
    scope_mode: str | None = None
    policy_id: str | None = None
    fail_closed: bool = False
    #: Which warn-mode threshold this check crossed for the first time in the
    #: current budget period: ``"warn"``, ``"limit"``, or ``None``. Claimed
    #: once per crossing so N creates in a row produce one notice, not N.
    warning: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "used_cpu_hours": self.used,
            "limit_cpu_hours": self.limit,
            "percent": self.percent,
            "mode": self.mode,
            "resets_at": self.resets_at,
            "allowed": self.allowed,
            "reason": self.reason,
            "requested_cpu_limit": self.requested_cpu_limit,
            "scope_mode": self.scope_mode,
            "policy_id": self.policy_id,
            "fail_closed": self.fail_closed,
            "warning": self.warning,
        }

    def as_exception(
        self,
        *,
        organization_id: str | None = None,
        user_id: str | None = None,
    ) -> SandboxQuotaExceeded:
        """Build the refusal this result describes."""
        if self.scope_mode == SCOPE_INDIVIDUAL and user_id:
            scope = f"user:{user_id}"
        elif self.scope_mode == SCOPE_INDIVIDUAL:
            scope = "user"
        else:
            scope = "org"
        return SandboxQuotaExceeded(
            used_cpu_hours=self.used,
            limit_cpu_hours=self.limit,
            scope=scope,
            mode=self.mode,
            resets_at=self.resets_at,
            organization_id=organization_id,
            user_id=user_id,
            policy_id=self.policy_id,
            message=self.reason if not self.allowed else None,
        )


@dataclass(slots=True)
class _CachedResolved:
    policies: list[ResolvedPolicy]
    expires_at: float


class SandboxLimitService:
    """Decides whether a sandbox create fits the monthly compute budget."""

    def __init__(self, pool: Any = None, *, repository: Any = None) -> None:
        self._pool = pool
        self._repo = repository
        self._resolved_cache: dict[tuple[str, str], _CachedResolved] = {}
        self._has_policy_cache: dict[str, tuple[bool, float]] = {}
        # (org, policy, scoped user, budget period) -> thresholds already
        # announced. Warn mode emits once per crossing; without this map every
        # create over the threshold would write another event.
        self._warning_marks: dict[tuple[str, str, str, str], set[str]] = {}

    # ── plumbing ───────────────────────────────────────────────────────────

    async def _repository(self) -> SandboxQuotaRepository:
        if self._repo is None:
            pool = self._pool
            if pool is None:
                from lucent.db import get_pool

                pool = await get_pool()
            self._repo = SandboxQuotaRepository(pool, on_change=self.invalidate)
        return self._repo

    def invalidate(self, organization_id: str | None = None) -> None:
        """Drop cached definitions for one organization (or all).

        Called both by repository writes through the ``on_change`` hook and by
        an admin surface that knows it changed something. The TTL covers other
        processes, which cannot see this call.
        """
        if organization_id is None:
            self._resolved_cache.clear()
            self._has_policy_cache.clear()
            return
        key = str(organization_id)
        self._has_policy_cache.pop(key, None)
        for cache_key in list(self._resolved_cache):
            if cache_key[0] == key:
                del self._resolved_cache[cache_key]

    @staticmethod
    def _cache_ttl() -> int:
        from lucent.settings import sandbox_limits_cache_ttl_seconds

        return max(int(sandbox_limits_cache_ttl_seconds()), 0)

    # ── settings (each read guarded so one bad row cannot break a create) ──

    @staticmethod
    def is_enabled() -> bool:
        try:
            from lucent.settings import sandbox_limits_enabled

            return bool(sandbox_limits_enabled())
        except Exception:  # noqa: BLE001 — default off, which allows creates
            logger.warning(
                "Sandbox limit enabled setting read failed; treating as disabled",
                exc_info=True,
            )
            return False

    @classmethod
    def enforcement_enabled(cls) -> bool:
        """False only when the deployment-wide mode is ``off``.

        Callers use this to skip the admission check entirely in ``off`` mode,
        so an operator who silences the feature pays no policy query at all. A
        settings read failure returns True and lets :meth:`admission_check`
        apply the configured fail-open/fail-closed policy.
        """
        try:
            return cls._enforcement_mode() != ENFORCEMENT_OFF
        except Exception:  # noqa: BLE001 — admission_check owns error policy
            return True

    @staticmethod
    def _fail_closed() -> bool:
        try:
            from lucent.settings import sandbox_limits_fail_closed

            return bool(sandbox_limits_fail_closed())
        except Exception:  # noqa: BLE001 — fail open is the safe default
            return False

    @staticmethod
    def _enforcement_mode() -> str:
        """Read the deployment-wide mode.

        Deliberately unguarded: this is read inside the admission guard, so a
        settings failure here must reach it and be handled by the configured
        fail-open/fail-closed policy rather than silently defaulting.
        """
        from lucent.settings import sandbox_limits_enforcement_mode

        mode = str(sandbox_limits_enforcement_mode()).strip().lower()
        if mode in (
            ENFORCEMENT_OFF,
            ENFORCEMENT_WARN,
            ENFORCEMENT_BLOCK_NEW,
            ENFORCEMENT_HARD,
        ):
            return mode
        return _DEFAULT_ENFORCEMENT_MODE

    @staticmethod
    def _warn_percent() -> int:
        from lucent.settings import sandbox_limits_warn_percent

        return int(sandbox_limits_warn_percent())

    @staticmethod
    def _month_timezone() -> str:
        from lucent.settings import sandbox_limits_month_timezone

        return str(sandbox_limits_month_timezone()).strip() or _DEFAULT_MONTH_TIMEZONE

    # ── admission ──────────────────────────────────────────────────────────

    async def admission_check(
        self,
        organization_id: str | None,
        user_id: str | None,
        requested_cpu_limit: float = 0.0,
        *,
        live_sandbox_ids: Iterable[str] | None = None,
        now: datetime | None = None,
    ) -> AdmissionResult:
        """Whether a new sandbox may be created right now.

        ``requested_cpu_limit`` is the new sandbox's reservation. It is carried
        on the result for the caller's refusal message but does not change the
        decision: a create starts at ~0 CPU-hours, so the threshold is
        ``used >= limit`` (``block_new``/``hard``) exactly as specified.

        ``live_sandbox_ids`` is the caller-confirmed set of running sandboxes
        whose accrual has not yet reached the ledger. Pass ``None`` (or an
        empty set) when there is nothing live; passing the set is what makes
        in-flight usage visible before the reconciliation sweep exists.
        """
        requested = float(requested_cpu_limit or 0.0)

        if not self.is_enabled():
            return self._allow(
                "sandbox compute limits are disabled",
                mode=ENFORCEMENT_OFF,
                requested=requested,
            )
        if not organization_id:
            # A context-less system call has no budget owner. Refusing it would
            # break bootstrap and maintenance work; token limits take the same
            # position.
            return self._allow(
                "no organization; sandbox limits not enforced",
                mode=ENFORCEMENT_OFF,
                requested=requested,
            )

        fail_closed = self._fail_closed()
        try:
            if await self._is_infrastructure(organization_id):
                return self._allow(
                    "infrastructure organization exempt",
                    mode=ENFORCEMENT_OFF,
                    requested=requested,
                )

            repo = await self._repository()
            if not await self._has_policies_cached(repo, organization_id):
                return self._allow(
                    "no sandbox quota policy",
                    mode=ENFORCEMENT_OFF,
                    requested=requested,
                )

            resolved = await self._resolved_cached(repo, organization_id, user_id)
            if not resolved:
                return self._allow(
                    "no applicable sandbox quota policy",
                    mode=ENFORCEMENT_OFF,
                    requested=requested,
                )

            return await self._decide(
                repo=repo,
                organization_id=organization_id,
                user_id=user_id,
                resolved=resolved,
                live_sandbox_ids=live_sandbox_ids,
                now=now,
                requested=requested,
            )
        except Exception as exc:  # noqa: BLE001 — the whole point is to contain it
            if fail_closed:
                logger.error(
                    "Sandbox quota admission failed and sandbox_limits.fail_closed "
                    "is set; refusing create (org=%s user=%s): %s",
                    organization_id,
                    user_id,
                    exc,
                    exc_info=True,
                )
                return AdmissionResult(
                    used=0.0,
                    limit=None,
                    mode=_DEFAULT_ENFORCEMENT_MODE,
                    resets_at=None,
                    allowed=False,
                    reason=(
                        "sandbox quota check failed and fail_closed is enabled: "
                        f"{exc}"
                    ),
                    requested_cpu_limit=requested,
                    fail_closed=True,
                )
            logger.warning(
                "Sandbox quota admission lookup failed; allowing create "
                "(org=%s user=%s): %s",
                organization_id,
                user_id,
                exc,
                exc_info=True,
            )
            return self._allow(
                f"sandbox quota check failed; failing open: {exc}",
                mode=ENFORCEMENT_OFF,
                requested=requested,
            )

    async def _decide(
        self,
        *,
        repo: Any,
        organization_id: str,
        user_id: str | None,
        resolved: list[ResolvedPolicy],
        live_sandbox_ids: Iterable[str] | None,
        now: datetime | None,
        requested: float,
    ) -> AdmissionResult:
        grants = await repo.active_grants_total(organization_id)

        # The tightest applicable budget is the one that will be hit first.
        # Ties go to the policy already most consumed, so the reported figures
        # name the constraint the caller is actually approaching.
        best: tuple[float, float, ResolvedPolicy, SandboxUsage] | None = None
        for entry in resolved:
            policy = entry.policy
            scoped_user = user_id if policy.scope_mode == SCOPE_INDIVIDUAL else None
            usage = await repo.usage_for_month(
                organization_id,
                scoped_user,
                policy.scope_mode,
                policy.month_timezone,
            )
            live = await repo.live_sandbox_accrual(
                organization_id,
                live_sandbox_ids,
                user_id=scoped_user,
                now=now,
            )
            used = float(usage.cpu_hours) + float(live)
            limit = float(policy.monthly_cpu_hours_limit) + float(grants)
            candidate = (limit, used, entry, usage)
            if best is None or limit < best[0] or (limit == best[0] and used > best[1]):
                best = candidate

        if best is None:  # defensive: resolved was non-empty, so unreachable
            return self._allow(
                "no applicable sandbox quota policy",
                mode=ENFORCEMENT_OFF,
                requested=requested,
            )

        limit, used, entry, usage = best
        policy = entry.policy
        mode = self._effective_mode(policy.enforcement_mode)
        percent = _percent(used, limit)
        resets_at = usage.resets_at or self._resets_at(policy.month_timezone)
        warning = (
            self._claim_warning(
                organization_id,
                policy,
                user_id,
                used,
                limit,
                percent,
                resets_at,
            )
            if mode == ENFORCEMENT_WARN
            else None
        )

        if used < limit:
            return AdmissionResult(
                used=used,
                limit=limit,
                mode=mode,
                resets_at=resets_at,
                allowed=True,
                reason=(
                    f"within sandbox compute limit ({used:.3f} of {limit:.3f} "
                    f"CPU-hours used this month)"
                ),
                percent=percent,
                requested_cpu_limit=requested,
                scope_mode=policy.scope_mode,
                policy_id=policy.id,
                warning=warning,
            )

        if mode in (ENFORCEMENT_OFF, ENFORCEMENT_WARN):
            reason = (
                f"sandbox compute limit reached ({used:.3f} of {limit:.3f} "
                f"CPU-hours this month) but mode is '{mode}', so new sandboxes "
                "are allowed"
            )
            if mode == ENFORCEMENT_WARN:
                logger.warning(
                    "Sandbox compute limit reached (warn mode): used=%s limit=%s "
                    "org=%s user=%s",
                    used,
                    limit,
                    organization_id,
                    user_id,
                )
            return AdmissionResult(
                used=used,
                limit=limit,
                mode=mode,
                resets_at=resets_at,
                allowed=True,
                reason=reason,
                percent=percent,
                requested_cpu_limit=requested,
                scope_mode=policy.scope_mode,
                policy_id=policy.id,
                warning=warning,
            )

        resets_text = _format_reset_instant(resets_at) or "the next month boundary"
        return AdmissionResult(
            used=used,
            limit=limit,
            mode=mode,
            resets_at=resets_at,
            allowed=False,
            reason=(
                f"Sandbox compute limit reached: {used:.1f} of {limit:.1f} "
                f"CPU-hours used this month; resets {resets_text}"
            ),
            percent=percent,
            requested_cpu_limit=requested,
            scope_mode=policy.scope_mode,
            policy_id=policy.id,
        )

    def _claim_warning(
        self,
        organization_id: str,
        policy: Any,
        user_id: str | None,
        used: float,
        limit: float,
        percent: float | None,
        resets_at: datetime | None,
    ) -> str | None:
        """Claim the right to announce a warn-mode crossing, once per period.

        Returns ``"warn"`` the first time usage reaches the threshold,
        ``"limit"`` the first time it reaches 100%, and ``None`` for a repeat
        within the same budget period. The threshold is the policy's own
        override when set, otherwise the deployment-wide default.
        """
        if percent is None:
            return None
        threshold = (
            int(policy.warn_percent)
            if policy.warn_percent is not None
            else self._warn_percent()
        )
        if percent >= 100.0:
            level = "limit"
        elif percent >= threshold:
            level = "warn"
        else:
            return None

        scoped_user = (
            str(user_id) if policy.scope_mode == SCOPE_INDIVIDUAL and user_id else ""
        )
        period = resets_at.isoformat() if resets_at else ""
        key = (str(organization_id), str(policy.id), scoped_user, period)
        levels = self._warning_marks.get(key)
        if levels is None:
            # Budgets roll over; drop marks from previous periods rather than
            # letting the map grow for the life of the process.
            if len(self._warning_marks) > 1024:
                self._warning_marks = {
                    existing: marked
                    for existing, marked in self._warning_marks.items()
                    if existing[3] == period
                }
            levels = set()
            self._warning_marks[key] = levels
        if level in levels:
            return None
        levels.add(level)
        logger.warning(
            "Sandbox compute usage crossed the %s threshold (%s) for org=%s "
            "user=%s: %.3f of %.3f CPU-hours",
            level,
            f"{percent:.1f}%",
            organization_id,
            user_id,
            used,
            limit,
        )
        return level

    def _effective_mode(self, policy_mode: str) -> str:
        """Reconcile the per-policy mode with the deployment-wide one.

        The policy chooses how its own budget behaves. The runtime setting can
        relax enforcement (``off`` silences it; ``warn`` caps everything at
        warning) but cannot escalate a policy that chose something milder. This
        keeps a per-policy ``off``/``warn`` meaningful during rollout while
        letting an operator calm the whole feature down in one place.
        """
        runtime = self._enforcement_mode()
        if runtime == ENFORCEMENT_OFF or policy_mode == ENFORCEMENT_OFF:
            return ENFORCEMENT_OFF
        if runtime == ENFORCEMENT_WARN:
            return ENFORCEMENT_WARN
        return policy_mode

    @staticmethod
    def _resets_at(month_timezone: str) -> datetime | None:
        """Next month boundary, used only when the ledger had no rows."""
        try:
            from lucent.db.sandbox_quota import month_window

            return month_window(datetime.now().astimezone(), month_timezone)[1]
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _allow(reason: str, *, mode: str, requested: float) -> AdmissionResult:
        return AdmissionResult(
            used=0.0,
            limit=None,
            mode=mode,
            resets_at=None,
            allowed=True,
            reason=reason,
            percent=None,
            requested_cpu_limit=requested,
        )

    async def _is_infrastructure(self, organization_id: str) -> bool:
        """Mirror the entitlement helper's ``__lucent``-prefix exemption."""
        from lucent.services.entitlements import is_infrastructure_organization

        pool = self._pool
        if pool is None and self._repo is not None:
            pool = getattr(self._repo, "pool", None)
        if pool is None:
            from lucent.db import get_pool

            pool = await get_pool()
        return await is_infrastructure_organization(pool, organization_id)

    # ── caches ─────────────────────────────────────────────────────────────

    async def _has_policies_cached(self, repo: Any, organization_id: str) -> bool:
        key = str(organization_id)
        now = time.monotonic()
        cached = self._has_policy_cache.get(key)
        if cached is not None and cached[1] > now:
            return cached[0]
        value = bool(await repo.has_policies(organization_id))
        self._has_policy_cache[key] = (value, now + self._cache_ttl())
        return value

    async def _resolved_cached(
        self,
        repo: Any,
        organization_id: str,
        user_id: str | None,
    ) -> list[ResolvedPolicy]:
        key = (str(organization_id), str(user_id) if user_id else "")
        now = time.monotonic()
        cached = self._resolved_cache.get(key)
        if cached is not None and cached.expires_at > now:
            return cached.policies
        policies = await repo.resolve_policies(organization_id, user_id)
        self._resolved_cache[key] = _CachedResolved(
            policies=policies, expires_at=now + self._cache_ttl()
        )
        return policies


def _percent(used: float, limit: float | None) -> float | None:
    if limit is None:
        return None
    if limit <= 0:
        return 100.0
    return round((used / limit) * 100.0, 3)


_service: SandboxLimitService | None = None
_service_lock = asyncio.Lock()


async def get_sandbox_limit_service(pool: Any = None) -> SandboxLimitService:
    """Return the process-wide limit service (created on first use)."""
    global _service
    if _service is None:
        async with _service_lock:
            if _service is None:
                _service = SandboxLimitService(pool)
    return _service


def reset_sandbox_limit_service() -> None:
    """Drop the singleton (tests, and after a settings change)."""
    global _service
    _service = None


def invalidate_sandbox_limit_cache(organization_id: str | None = None) -> None:
    """Invalidate the process-wide service's policy cache, if it exists.

    Synchronous so the repository can call it from a write path without
    awaiting. Creating the singleton just to invalidate it would be wasteful;
    a service that does not exist has no stale cache.
    """
    if _service is not None:
        _service.invalidate(organization_id)


__all__ = [
    "AdmissionResult",
    "SandboxLimitService",
    "SandboxQuotaExceeded",
    "get_sandbox_limit_service",
    "invalidate_sandbox_limit_cache",
    "reset_sandbox_limit_service",
]
