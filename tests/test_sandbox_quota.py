"""Unit tests for sandbox compute quotas (repository math + admission service).

These are pure tests: no database, no running stack. The SQL aggregates are
exercised separately by the integration cases at the bottom, which only run
when the isolated test database fixture is requested.

What matters here, and why:

* the calendar-month boundary charges a run that starts at 23:59 on the last
  day **wholly** to that month (the ledger is one row per sandbox);
* the tightest applicable policy wins, with unexpired grants added;
* only ``resource_type='sandbox'`` is summed for compute (task 0's
  double-count recommendation);
* an infrastructure organization is exempt before any query runs;
* admission fails open by default and closed only when configured.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from lucent.db import OrganizationRepository, UserRepository
from lucent.db.resource_usage import ResourceUsageRepository
from lucent.db.sandbox_quota import (
    COMPUTE_RESOURCE_TYPES,
    ENFORCEMENT_BLOCK_NEW,
    ENFORCEMENT_OFF,
    ENFORCEMENT_WARN,
    SCOPE_GLOBAL,
    SCOPE_INDIVIDUAL,
    QuotaAssignment,
    ResolvedPolicy,
    SandboxQuotaPolicy,
    SandboxQuotaRepository,
    SandboxUsage,
    month_window,
    run_in_month,
)
from lucent.services.sandbox_quota import SandboxLimitService

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _policy(
    limit: float,
    *,
    mode: str = ENFORCEMENT_BLOCK_NEW,
    scope: str = SCOPE_GLOBAL,
    tz: str = "UTC",
    policy_id: str | None = None,
    enabled: bool = True,
) -> ResolvedPolicy:
    policy = SandboxQuotaPolicy(
        id=policy_id or str(uuid4()),
        organization_id="org",
        scope_mode=scope,
        monthly_cpu_hours_limit=limit,
        enforcement_mode=mode,
        warn_percent=None,
        month_timezone=tz,
        enabled=enabled,
    )
    return ResolvedPolicy(
        policy=policy,
        matched_assignments=(
            QuotaAssignment(
                id=str(uuid4()),
                policy_id=policy.id,
                principal_type="org",
                principal_id=None,
            ),
        ),
    )


class FakeQuotaRepository:
    """A stand-in for the aggregation layer, recording every call."""

    pool = object()

    def __init__(
        self,
        *,
        has_policies_value: bool = True,
        policies: list[ResolvedPolicy] | None = None,
        grants: float = 0.0,
        usage: SandboxUsage | None = None,
        live: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        self.has_policies_value = has_policies_value
        self.policies = policies or []
        self.grants = grants
        self.usage = usage or SandboxUsage()
        self.live = live
        self.error = error
        self.calls: list[tuple] = []

    async def has_policies(self, organization_id):
        self.calls.append(("has_policies", organization_id))
        if self.error:
            raise self.error
        return self.has_policies_value

    async def resolve_policies(self, organization_id, user_id):
        self.calls.append(("resolve_policies", organization_id, user_id))
        return list(self.policies)

    async def active_grants_total(self, organization_id, at=None):
        self.calls.append(("active_grants_total", organization_id))
        return self.grants

    async def usage_for_month(self, organization_id, user_id, scope_mode, month_timezone):
        self.calls.append(
            ("usage_for_month", organization_id, user_id, scope_mode, month_timezone)
        )
        return self.usage

    async def live_sandbox_accrual(
        self, organization_id, sandbox_ids, *, user_id=None, now=None
    ):
        self.calls.append(
            ("live_sandbox_accrual", organization_id, tuple(sandbox_ids or ()), user_id)
        )
        return self.live


def configure_settings(
    monkeypatch,
    *,
    enabled: bool = True,
    mode: str = ENFORCEMENT_BLOCK_NEW,
    fail_closed: bool = False,
    warn_percent: int = 80,
    month_timezone: str = "UTC",
    ttl: int = 0,
) -> None:
    """Point the service's settings reads at explicit values."""
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_enabled",
        lambda *, organization_id=None: enabled,
    )
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_enforcement_mode",
        lambda *, organization_id=None: mode,
    )
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_fail_closed",
        lambda *, organization_id=None: fail_closed,
    )
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_warn_percent",
        lambda *, organization_id=None: warn_percent,
    )
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_month_timezone",
        lambda *, organization_id=None: month_timezone,
    )
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_cache_ttl_seconds",
        lambda *, organization_id=None: ttl,
    )


@pytest.fixture(autouse=True)
def _not_infrastructure(monkeypatch):
    """By default the org is not ``__lucent*``; individual tests override."""

    async def _false(pool, organization_id):
        return False

    monkeypatch.setattr(
        "lucent.services.entitlements.is_infrastructure_organization", _false
    )


# ---------------------------------------------------------------------------
# Month boundary math
# ---------------------------------------------------------------------------


def test_month_window_utc():
    start, end = month_window(datetime(2026, 12, 15, 12, tzinfo=UTC), "UTC")
    assert start == datetime(2026, 12, 1, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, tzinfo=UTC)


def test_month_window_respects_timezone():
    # 2027-01-01 03:00 UTC is still 2026-12-31 22:00 in New York, so the
    # governing month is December. Its boundaries are local midnights.
    now = datetime(2027, 1, 1, 3, 0, tzinfo=UTC)
    start, end = month_window(now, "America/New_York")
    assert start == datetime(2026, 12, 1, 5, 0, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, 5, 0, tzinfo=UTC)


def test_run_started_2359_last_day_charges_wholly_to_that_month():
    """A run at 23:59 on Dec 31 belongs to December even though it ends in Jan."""
    now = datetime(2026, 12, 31, 23, 59, 45, tzinfo=UTC)
    started = datetime(2026, 12, 31, 23, 59, 30, tzinfo=UTC)

    assert run_in_month(started, now, "UTC") is True

    # It is inside [start, end) by its *start*, so the whole interval is
    # summed; no clipping at the boundary.
    start, end = month_window(now, "UTC")
    ended = started + timedelta(hours=1)
    assert start <= started < end
    assert ended > end  # the interval itself crosses the boundary
    assert run_in_month(started, now, "UTC")


def test_run_at_first_moment_of_next_month_is_next_month():
    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert run_in_month(datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC), now, "UTC") is False


def test_run_in_month_uses_policy_timezone():
    # "Now" is 2027-01-01 04:30 UTC, which is still 2026-12-31 23:30 in New
    # York. The run started 2026-12-31 23:00 UTC (18:00 New York):
    #   * UTC month for "now" is January, so the December run is excluded;
    #   * New York month for "now" is December, so the run is included.
    now = datetime(2027, 1, 1, 4, 30, tzinfo=UTC)
    started = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)
    assert run_in_month(started, now, "America/New_York") is True
    assert run_in_month(started, now, "UTC") is False


def test_unknown_timezone_is_rejected():
    with pytest.raises(ValueError):
        month_window(datetime(2026, 12, 1, tzinfo=UTC), "Not/AZone")


# ---------------------------------------------------------------------------
# Counting predicate
# ---------------------------------------------------------------------------


def test_only_sandbox_rows_are_compute():
    """Task 0: compute is sandbox rows only; tool runs count invocations only."""
    assert COMPUTE_RESOURCE_TYPES == ("sandbox",)
    assert "managed_tool_run" not in COMPUTE_RESOURCE_TYPES


# ---------------------------------------------------------------------------
# Admission decisions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_feature_allows_without_any_query(monkeypatch):
    configure_settings(monkeypatch, enabled=False)
    repo = FakeQuotaRepository(policies=[_policy(1)])
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 2.0)

    assert result.allowed is True
    assert result.mode == ENFORCEMENT_OFF
    assert repo.calls == []


@pytest.mark.asyncio
async def test_no_policy_allows(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(has_policies_value=False)
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is True
    assert "no sandbox quota policy" in result.reason


@pytest.mark.asyncio
async def test_tightest_policy_wins(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = FakeQuotaRepository(
        policies=[_policy(10, policy_id="loose"), _policy(5, policy_id="tight")],
        usage=SandboxUsage(cpu_hours=6),
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is False
    assert result.limit == 5
    assert result.used == 6
    assert result.policy_id == "tight"


@pytest.mark.asyncio
async def test_under_tightest_limit_allows(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(5)], usage=SandboxUsage(cpu_hours=4.999)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is True
    assert result.percent is not None


@pytest.mark.asyncio
async def test_grant_lifts_the_ceiling(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(5)], grants=3, usage=SandboxUsage(cpu_hours=6)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.limit == 8  # 5 + 3 unexpired CPU-hours
    assert result.used == 6
    assert result.allowed is True


@pytest.mark.asyncio
async def test_expired_grant_does_not_lift_the_ceiling(monkeypatch):
    """Only unexpired grants count; the repository reports the active sum."""
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(5)], grants=0, usage=SandboxUsage(cpu_hours=6)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.limit == 5
    assert result.allowed is False


@pytest.mark.asyncio
async def test_live_sandbox_accrual_is_added(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(10)], usage=SandboxUsage(cpu_hours=8), live=3
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check(
        "org", "user", 1.0, live_sandbox_ids=["sandbox-1", "sandbox-2"]
    )

    assert result.used == 11
    assert result.allowed is False
    live_calls = [call for call in repo.calls if call[0] == "live_sandbox_accrual"]
    assert live_calls[-1][2] == ("sandbox-1", "sandbox-2")


@pytest.mark.asyncio
async def test_individual_scope_queries_the_user(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(10, scope=SCOPE_INDIVIDUAL)], usage=SandboxUsage(cpu_hours=1)
    )
    service = SandboxLimitService(repository=repo)

    await service.admission_check("org", "user-42", 1.0)

    usage_calls = [call for call in repo.calls if call[0] == "usage_for_month"]
    assert usage_calls[-1][2] == "user-42"
    live_calls = [call for call in repo.calls if call[0] == "live_sandbox_accrual"]
    assert live_calls[-1][3] == "user-42"


@pytest.mark.asyncio
async def test_global_scope_sums_the_organization(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(10, scope=SCOPE_GLOBAL)], usage=SandboxUsage(cpu_hours=1)
    )
    service = SandboxLimitService(repository=repo)

    await service.admission_check("org", "user-42", 1.0)

    usage_calls = [call for call in repo.calls if call[0] == "usage_for_month"]
    assert usage_calls[-1][2] is None
    live_calls = [call for call in repo.calls if call[0] == "live_sandbox_accrual"]
    assert live_calls[-1][3] is None


@pytest.mark.asyncio
async def test_warn_mode_allows_over_limit(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_WARN)
    repo = FakeQuotaRepository(
        policies=[_policy(5, mode=ENFORCEMENT_WARN)], usage=SandboxUsage(cpu_hours=100)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is True
    assert result.mode == ENFORCEMENT_WARN
    assert "warn" in result.reason


@pytest.mark.asyncio
async def test_off_mode_allows_over_limit(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_OFF)
    repo = FakeQuotaRepository(
        policies=[_policy(5)], usage=SandboxUsage(cpu_hours=100)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is True
    assert result.mode == ENFORCEMENT_OFF


@pytest.mark.asyncio
async def test_zero_limit_blocks_new_creates(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(policies=[_policy(0)], usage=SandboxUsage(cpu_hours=0))
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is False
    assert result.limit == 0


@pytest.mark.asyncio
async def test_infrastructure_org_is_exempt_before_any_query(monkeypatch):
    configure_settings(monkeypatch, enabled=True)

    async def _true(pool, organization_id):
        return True

    monkeypatch.setattr(
        "lucent.services.entitlements.is_infrastructure_organization", _true
    )
    repo = FakeQuotaRepository(policies=[_policy(1)], usage=SandboxUsage(cpu_hours=100))
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("__lucent_system__", "user", 1.0)

    assert result.allowed is True
    assert "infrastructure" in result.reason
    assert repo.calls == []


@pytest.mark.asyncio
async def test_fail_open_by_default(monkeypatch):
    configure_settings(monkeypatch, enabled=True, fail_closed=False)
    repo = FakeQuotaRepository(error=RuntimeError("db is down"))
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is True
    assert result.fail_closed is False
    assert "failing open" in result.reason


@pytest.mark.asyncio
async def test_fail_closed_when_configured(monkeypatch):
    configure_settings(monkeypatch, enabled=True, fail_closed=True)
    repo = FakeQuotaRepository(error=RuntimeError("db is down"))
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is False
    assert result.fail_closed is True
    assert "fail_closed" in result.reason


@pytest.mark.asyncio
async def test_policy_cache_avoids_repeat_queries(monkeypatch):
    configure_settings(monkeypatch, enabled=True, ttl=60)
    repo = FakeQuotaRepository(policies=[_policy(10)], usage=SandboxUsage(cpu_hours=1))
    service = SandboxLimitService(repository=repo)

    await service.admission_check("org", "user", 1.0)
    first_policy_calls = [
        call for call in repo.calls
        if call[0] in ("has_policies", "resolve_policies")
    ]
    await service.admission_check("org", "user", 1.0)

    policy_calls = [
        call for call in repo.calls
        if call[0] in ("has_policies", "resolve_policies")
    ]
    # has_policies is cached and resolution is cached; consumption is live.
    assert len(first_policy_calls) == 2
    assert len(policy_calls) == 2


@pytest.mark.asyncio
async def test_invalidate_drops_cached_policies(monkeypatch):
    configure_settings(monkeypatch, enabled=True, ttl=3600)
    repo = FakeQuotaRepository(policies=[_policy(10)], usage=SandboxUsage(cpu_hours=1))
    service = SandboxLimitService(repository=repo)

    await service.admission_check("org", "user", 1.0)
    service.invalidate("org")
    await service.admission_check("org", "user", 1.0)

    has_calls = [call for call in repo.calls if call[0] == "has_policies"]
    assert len(has_calls) == 2


# ---------------------------------------------------------------------------
# Settings definitions
# ---------------------------------------------------------------------------


def test_sandbox_limit_settings_are_registered_with_expected_defaults():
    from lucent import settings

    expected = {
        "enabled": False,
        "enforcement_mode": "block_new",
        "warn_percent": 80,
        "month_timezone": "UTC",
        "cache_ttl_seconds": 15,
        "fail_closed": False,
        "capacity_admission": False,
        "sweep_seconds": 60,
    }
    for key, default in expected.items():
        definition = settings.get_runtime_setting_definition(f"sandbox_limits.{key}")
        assert definition is not None, key
        assert definition.default == default, key
        assert definition.env_var == f"LUCENT_SANDBOX_LIMITS_{key.upper()}"
        assert definition.section == "Sandbox limits"
        assert definition.title
        assert definition.description


# ---------------------------------------------------------------------------
# Integration: the SQL aggregates (test database only)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def quota_env(db_pool, delete_test_organizations):
    prefix = f"sq_{uuid4().hex[:8]}_"
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}org")
    user = await UserRepository(db_pool).create(
        external_id=f"{prefix}user",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}user@test.com",
        display_name="Quota User",
        role="member",
    )
    yield {"org": org, "user": user, "prefix": prefix}
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM resource_usage_events WHERE organization_id = $1",
            UUID(str(org["id"])),
        )
        await delete_test_organizations(conn, [f"{prefix}%"])


@pytest.mark.asyncio
async def test_usage_for_month_charges_last_moment_fully_and_ignores_tool_rows(
    db_pool, quota_env
):
    """The last-minute run is charged wholly to the month; tool rows never add compute."""
    organization_id = quota_env["org"]["id"]
    repo = SandboxQuotaRepository(db_pool)
    ledger = ResourceUsageRepository(db_pool)

    _, end = month_window(datetime.now(UTC), "UTC")
    started = end - timedelta(minutes=1)  # 23:59 on the last day, UTC
    ended = started + timedelta(hours=1)  # crosses the boundary

    await ledger.record_interval(
        organization_id=organization_id,
        organization_name="quota-test",
        sandbox_id=str(uuid4()),
        started_at=started,
        ended_at=ended,
        cpu_limit=2.0,
        source="task",
        outcome="destroyed",
    )
    # A tool run in the same month: same container conceptually, no compute.
    await ledger.record_interval(
        organization_id=organization_id,
        organization_name="quota-test",
        managed_tool_run_id=str(uuid4()),
        started_at=started,
        ended_at=ended,
        source="managed_tool",
        outcome="completed",
    )

    usage = await repo.usage_for_month(
        organization_id, None, SCOPE_GLOBAL, "UTC"
    )

    assert usage.intervals == 1  # the tool row is not a compute interval
    assert usage.cpu_hours == 2.0  # 2 cores * 1 hour, counted in full
    assert usage.duration_seconds == 3600
    assert usage.resets_at is not None


@pytest.mark.asyncio
async def test_resolution_grants_and_report(db_pool, quota_env):
    organization_id = quota_env["org"]["id"]
    user_id = quota_env["user"]["id"]
    repo = SandboxQuotaRepository(db_pool)
    now = datetime.now(UTC)

    org_policy = await repo.create_policy(
        organization_id, monthly_cpu_hours_limit=10, scope_mode=SCOPE_GLOBAL
    )
    user_policy = await repo.create_policy(
        organization_id, monthly_cpu_hours_limit=4, scope_mode=SCOPE_INDIVIDUAL
    )
    unassigned = await repo.create_policy(
        organization_id, monthly_cpu_hours_limit=1
    )
    await repo.assign(
        org_policy["id"], organization_id=organization_id, principal_type="org"
    )
    await repo.assign(
        user_policy["id"],
        organization_id=organization_id,
        principal_type="user",
        principal_id=user_id,
    )

    assert await repo.has_policies(organization_id) is True

    resolved = await repo.resolve_policies(organization_id, user_id)
    resolved_ids = {entry.policy.id for entry in resolved}
    assert resolved_ids == {org_policy["id"], user_policy["id"]}
    assert unassigned["id"] not in resolved_ids

    # Grants: expired ones contribute nothing.
    await repo.create_grant(
        organization_id,
        cpu_hours=5,
        expires_at=now - timedelta(hours=1),
        reason="expired",
    )
    await repo.create_grant(
        organization_id,
        cpu_hours=3,
        expires_at=now + timedelta(days=1),
        reason="active",
    )
    assert await repo.active_grants_total(organization_id, now) == 3
    # Before the first grant expired, both were in effect.
    assert (
        await repo.active_grants_total(organization_id, now - timedelta(days=2))
        == 8
    )

    report = await repo.consumption_report(organization_id, user_id)
    assert report["used"] == 0.0
    assert report["limit"] == 4 + 3  # tightest policy + active grants
    assert report["resets_at"] is not None
    assert {row["policy_id"] for row in report["policies"]} == resolved_ids


# ---------------------------------------------------------------------------
# Cache invalidation plumbing
# ---------------------------------------------------------------------------


def test_repository_invalidator_prefers_its_callback():
    calls: list[str] = []
    repo = SandboxQuotaRepository(pool=None, on_change=lambda org: calls.append(org))

    repo._invalidate("org-cb")

    assert calls == ["org-cb"]


def test_repository_invalidator_falls_back_to_service_cache(monkeypatch):
    calls: list[str | None] = []
    monkeypatch.setattr(
        "lucent.services.sandbox_quota.invalidate_sandbox_limit_cache",
        lambda organization_id=None: calls.append(organization_id),
    )
    repo = SandboxQuotaRepository(pool=None)

    repo._invalidate("org-direct")

    assert calls == ["org-direct"]


def test_module_level_invalidation_reaches_the_singleton(monkeypatch):
    import lucent.services.sandbox_quota as service_module

    calls: list[str | None] = []

    class _FakeService:
        def invalidate(self, organization_id=None):
            calls.append(organization_id)

    monkeypatch.setattr(service_module, "_service", _FakeService())

    service_module.invalidate_sandbox_limit_cache("org-singleton")

    assert calls == ["org-singleton"]


@pytest.mark.asyncio
async def test_settings_error_during_decision_fails_open(monkeypatch):
    configure_settings(monkeypatch, enabled=True, fail_closed=False)
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_enforcement_mode",
        lambda *, organization_id=None: (_ for _ in ()).throw(
            RuntimeError("settings unavailable")
        ),
    )
    repo = FakeQuotaRepository(
        policies=[_policy(10)], usage=SandboxUsage(cpu_hours=1)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is True
    assert "failing open" in result.reason


@pytest.mark.asyncio
async def test_settings_error_during_decision_fails_closed_when_configured(monkeypatch):
    configure_settings(monkeypatch, enabled=True, fail_closed=True)
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_enforcement_mode",
        lambda *, organization_id=None: (_ for _ in ()).throw(
            RuntimeError("settings unavailable")
        ),
    )
    repo = FakeQuotaRepository(
        policies=[_policy(10)], usage=SandboxUsage(cpu_hours=1)
    )
    service = SandboxLimitService(repository=repo)

    result = await service.admission_check("org", "user", 1.0)

    assert result.allowed is False
    assert result.fail_closed is True
