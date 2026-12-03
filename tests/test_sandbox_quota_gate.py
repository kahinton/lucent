"""The admission gate at ``SandboxManager.create`` and its refusal surfaces.

These are unit tests: a fake quota repository, a fake container backend, and no
database. What they pin down is the contract that makes the cap trustworthy:

* disabled (or ``mode=off``) changes nothing and issues no policy query;
* an over-limit create raises :class:`SandboxQuotaExceeded` with the real
  numbers and never reaches the backend;
* a grant lifts the ceiling, ``individual`` scopes are per-user, and an
  infrastructure org is exempt;
* ``fail_closed`` flips a lookup error from allow to refuse;
* warn mode announces a crossing once per budget period, not per sandbox;
* the daemon lifecycle carries the refusal into a failure meta the dispatch
  site can turn into a task event and a legible task failure.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from lucent.db.sandbox_quota import (
    ENFORCEMENT_BLOCK_NEW,
    ENFORCEMENT_HARD,
    ENFORCEMENT_OFF,
    ENFORCEMENT_WARN,
    SCOPE_GLOBAL,
    SCOPE_INDIVIDUAL,
    QuotaAssignment,
    ResolvedPolicy,
    SandboxQuotaPolicy,
    SandboxUsage,
)
from lucent.sandbox.manager import SandboxManager
from lucent.sandbox.models import SandboxConfig, SandboxInfo, SandboxStatus
from lucent.services.sandbox_quota import (
    SandboxLimitService,
    SandboxQuotaExceeded,
)

RESET = datetime(2027, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _not_infrastructure(monkeypatch):
    """Keep the entitlement lookup off the database; individual tests override."""

    async def _false(pool, organization_id):
        return False

    monkeypatch.setattr(
        "lucent.services.entitlements.is_infrastructure_organization", _false
    )


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeQuotaRepository:
    pool = object()

    def __init__(
        self,
        *,
        has_policies_value: bool = True,
        policies: list[ResolvedPolicy] | None = None,
        grants: float = 0.0,
        usage: SandboxUsage | None = None,
        usage_by_user: dict[str | None, SandboxUsage] | None = None,
        live: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        self.has_policies_value = has_policies_value
        self.policies = policies or []
        self.grants = grants
        self.usage = usage or SandboxUsage()
        self.usage_by_user = usage_by_user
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
        if self.usage_by_user is not None:
            return self.usage_by_user.get(user_id, SandboxUsage())
        return self.usage

    async def live_sandbox_accrual(
        self, organization_id, sandbox_ids, *, user_id=None, now=None
    ):
        self.calls.append(
            ("live_sandbox_accrual", organization_id, tuple(sandbox_ids or ()), user_id)
        )
        return self.live


class FakeBackend:
    def __init__(self, *, status: SandboxStatus = SandboxStatus.READY) -> None:
        self.status = status
        self.created: list[SandboxConfig] = []

    async def create(self, config: SandboxConfig) -> SandboxInfo:
        self.created.append(config)
        return SandboxInfo(
            id=str(uuid4()),
            name=config.name or "test-sandbox",
            status=self.status,
            config=config,
            ready_at=datetime.now(UTC) if self.status == SandboxStatus.READY else None,
        )


class FakeSandboxRepository:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.statuses: list[tuple] = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return kwargs

    async def update_status(self, sandbox_id, status, **kwargs):
        self.statuses.append((sandbox_id, status, kwargs))


def _policy(
    limit: float,
    *,
    mode: str = ENFORCEMENT_BLOCK_NEW,
    scope: str = SCOPE_GLOBAL,
    warn_percent: int | None = None,
) -> ResolvedPolicy:
    policy = SandboxQuotaPolicy(
        id=str(uuid4()),
        organization_id="org",
        scope_mode=scope,
        monthly_cpu_hours_limit=limit,
        enforcement_mode=mode,
        warn_percent=warn_percent,
        month_timezone="UTC",
        enabled=True,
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


def configure_settings(
    monkeypatch,
    *,
    enabled: bool = True,
    mode: str = ENFORCEMENT_BLOCK_NEW,
    fail_closed: bool = False,
    warn_percent: int = 80,
    ttl: int = 0,
) -> None:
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
        lambda *, organization_id=None: "UTC",
    )
    monkeypatch.setattr(
        "lucent.settings.sandbox_limits_cache_ttl_seconds",
        lambda *, organization_id=None: ttl,
    )
    monkeypatch.setattr(
        "lucent.sandbox.manager.sandboxes_enabled",
        lambda *, organization_id=None: True,
    )


def wire_service(monkeypatch, repo: FakeQuotaRepository) -> SandboxLimitService:
    """Point the manager's lazy service lookup at one seeded service."""
    service = SandboxLimitService(repository=repo)

    async def _get(pool=None):
        return service

    monkeypatch.setattr(
        "lucent.services.sandbox_quota.get_sandbox_limit_service", _get
    )
    return service


def make_manager(backend: FakeBackend) -> tuple[SandboxManager, FakeSandboxRepository]:
    manager = SandboxManager.__new__(SandboxManager)
    manager._backend = backend
    manager._sandbox_bridge_api_keys = {}
    manager._last_activity = {}
    manager._idle_timeout_config = {}
    manager._credential_expiry = {}
    manager._cleanup_tasks = {}
    manager._idle_sweep_task = None
    manager._reconciler = None
    manager._reconcile_enabled = False
    repo = FakeSandboxRepository()

    async def _repo():
        return repo

    manager._repo = _repo
    manager._ensure_idle_sweep = lambda: None
    return manager, repo


def _config(user_id: str = "user-a", *, task_id: str | None = None) -> SandboxConfig:
    return SandboxConfig(
        organization_id="org",
        requesting_user_id=user_id,
        task_id=task_id,
        cpu_limit=2.0,
        timeout_seconds=0,
        idle_timeout_seconds=0,
    )


# ---------------------------------------------------------------------------
# Gate: inert when it should be
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_allows_without_any_query(monkeypatch):
    configure_settings(monkeypatch, enabled=False)
    repo = FakeQuotaRepository(policies=[_policy(1)])
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    info = await manager.create(_config())

    assert info.status == SandboxStatus.READY
    assert len(backend.created) == 1
    assert repo.calls == []


@pytest.mark.asyncio
async def test_off_mode_allows_without_any_query(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_OFF)
    repo = FakeQuotaRepository(policies=[_policy(1)], usage=SandboxUsage(cpu_hours=99))
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    info = await manager.create(_config())

    assert info.status == SandboxStatus.READY
    assert repo.calls == []


@pytest.mark.asyncio
async def test_no_policy_allows(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(has_policies_value=False)
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    await manager.create(_config())

    assert len(backend.created) == 1
    assert repo.calls == [("has_policies", "org")]


# ---------------------------------------------------------------------------
# Gate: refusal carries the numbers and provisions nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_over_limit_refuses_with_numbers_and_no_container(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = FakeQuotaRepository(
        policies=[_policy(100)],
        usage=SandboxUsage(cpu_hours=120, resets_at=RESET),
    )
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, sandbox_repo = make_manager(backend)

    with pytest.raises(SandboxQuotaExceeded) as raised:
        await manager.create(_config())

    exc = raised.value
    assert exc.used_cpu_hours == 120
    assert exc.limit_cpu_hours == 100
    assert exc.scope == "org"
    assert exc.mode == ENFORCEMENT_BLOCK_NEW
    assert exc.resets_at == RESET
    assert (
        str(exc)
        == "Sandbox compute limit reached: 120.0 of 100.0 CPU-hours used this "
        "month; resets 2027-01-01T00:00:00Z"
    )
    assert backend.created == []
    assert sandbox_repo.created == []


@pytest.mark.asyncio
async def test_grant_lifts_the_ceiling_and_allows(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(100)],
        grants=30,
        usage=SandboxUsage(cpu_hours=120, resets_at=RESET),
    )
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    info = await manager.create(_config())

    assert info.status == SandboxStatus.READY
    assert len(backend.created) == 1


@pytest.mark.asyncio
async def test_individual_scope_refuses_over_user_and_passes_under_user(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(100, scope=SCOPE_INDIVIDUAL)],
        usage_by_user={
            "user-a": SandboxUsage(cpu_hours=10, resets_at=RESET),
            "user-b": SandboxUsage(cpu_hours=120, resets_at=RESET),
        },
    )
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    with pytest.raises(SandboxQuotaExceeded) as raised:
        await manager.create(_config("user-b"))

    assert raised.value.scope == "user:user-b"
    assert raised.value.used_cpu_hours == 120
    assert backend.created == []

    info = await manager.create(_config("user-a"))
    assert info.status == SandboxStatus.READY
    assert len(backend.created) == 1


@pytest.mark.asyncio
async def test_fail_open_allows_on_lookup_error(monkeypatch):
    configure_settings(monkeypatch, enabled=True, fail_closed=False)
    repo = FakeQuotaRepository(error=RuntimeError("db is down"))
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    info = await manager.create(_config())

    assert info.status == SandboxStatus.READY
    assert len(backend.created) == 1


@pytest.mark.asyncio
async def test_fail_closed_refuses_on_lookup_error(monkeypatch):
    configure_settings(monkeypatch, enabled=True, fail_closed=True)
    repo = FakeQuotaRepository(error=RuntimeError("db is down"))
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    with pytest.raises(SandboxQuotaExceeded) as raised:
        await manager.create(_config())

    assert "fail_closed" in str(raised.value)
    assert raised.value.limit_cpu_hours is None
    assert backend.created == []


@pytest.mark.asyncio
async def test_infrastructure_org_is_exempt(monkeypatch):
    configure_settings(monkeypatch, enabled=True)
    repo = FakeQuotaRepository(
        policies=[_policy(1)], usage=SandboxUsage(cpu_hours=100)
    )
    wire_service(monkeypatch, repo)

    async def _true(pool, organization_id):
        return True

    monkeypatch.setattr(
        "lucent.services.entitlements.is_infrastructure_organization", _true
    )
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    info = await manager.create(_config())

    assert info.status == SandboxStatus.READY
    assert repo.calls == []


# ---------------------------------------------------------------------------
# Warn mode: once per crossing, not per sandbox
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_warn_crossing_is_emitted_once_per_threshold(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_WARN, warn_percent=80)
    repo = FakeQuotaRepository(
        policies=[_policy(10, mode=ENFORCEMENT_WARN)],
        usage=SandboxUsage(cpu_hours=8, resets_at=RESET),
    )
    service = SandboxLimitService(repository=repo)

    first = await service.admission_check("org", "user-a", 1.0)
    second = await service.admission_check("org", "user-a", 1.0)
    assert first.warning == "warn"
    assert second.warning is None

    repo.usage = SandboxUsage(cpu_hours=10, resets_at=RESET)
    at_limit = await service.admission_check("org", "user-a", 1.0)
    repeat = await service.admission_check("org", "user-a", 1.0)
    assert at_limit.warning == "limit"
    assert repeat.warning is None


@pytest.mark.asyncio
async def test_warn_mode_records_one_task_event_per_crossing(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_WARN)
    repo = FakeQuotaRepository(
        policies=[_policy(10, mode=ENFORCEMENT_WARN)],
        usage=SandboxUsage(cpu_hours=8, resets_at=RESET),
    )
    wire_service(monkeypatch, repo)
    backend = FakeBackend()
    manager, _ = make_manager(backend)

    async def _prepare(config):
        # A task id would normally mint a bridge key against the database.
        return config, None, None

    manager._prepare_bridge = _prepare

    async def _pool():
        return object()

    manager._pool = _pool
    events: list[dict] = []

    async def _add_event(self, task_id, event_type, detail=None, metadata=None, org_id=None):
        events.append(
            {
                "task_id": task_id,
                "event_type": event_type,
                "detail": detail,
                "metadata": metadata,
                "org_id": org_id,
            }
        )

    monkeypatch.setattr(
        "lucent.db.requests.RequestRepository.add_task_event", _add_event
    )

    await manager.create(_config("user-a", task_id="task-warn-1"))
    await manager.create(_config("user-a", task_id="task-warn-2"))

    assert len(events) == 1
    assert events[0]["event_type"] == "sandbox_quota_warning"
    assert events[0]["metadata"]["used_cpu_hours"] == 8
    assert events[0]["metadata"]["limit_cpu_hours"] == 10
    assert events[0]["metadata"]["level"] == "warn"


# ---------------------------------------------------------------------------
# Hard mode: only confirmed-live sandboxes, only when the policy says hard
# ---------------------------------------------------------------------------


def _reconciler_with(rows: dict[str, dict]) -> SimpleNamespace:
    """Stand-in for the reconciler's last successful observation."""
    return SimpleNamespace(confirmed_live_rows=rows)


def _live_row(user_id: str | None) -> dict:
    return {"organization_id": "org", "created_by": user_id}


def _record_destroys(manager) -> list[str]:
    destroyed: list[str] = []

    async def _destroy(sandbox_id):
        destroyed.append(sandbox_id)

    manager.destroy = _destroy
    return destroyed


@pytest.mark.asyncio
async def test_hard_mode_destroys_confirmed_live_over_budget(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = FakeQuotaRepository(
        policies=[_policy(100, mode=ENFORCEMENT_HARD)],
        usage=SandboxUsage(cpu_hours=120, resets_at=RESET),
    )
    wire_service(monkeypatch, repo)
    manager, _ = make_manager(FakeBackend())
    manager._reconciler = _reconciler_with(
        {"sandbox-a": _live_row("user-a"), "sandbox-b": _live_row("user-a")}
    )
    destroyed = _record_destroys(manager)

    await manager._enforce_hard_quota()

    assert destroyed == ["sandbox-a", "sandbox-b"]


@pytest.mark.asyncio
async def test_block_new_never_destroys_running_sandboxes(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = FakeQuotaRepository(
        policies=[_policy(100, mode=ENFORCEMENT_BLOCK_NEW)],
        usage=SandboxUsage(cpu_hours=120, resets_at=RESET),
    )
    wire_service(monkeypatch, repo)
    manager, _ = make_manager(FakeBackend())
    manager._reconciler = _reconciler_with({"sandbox-a": _live_row("user-a")})
    destroyed = _record_destroys(manager)

    await manager._enforce_hard_quota()

    assert destroyed == []


@pytest.mark.asyncio
async def test_hard_individual_mode_destroys_only_the_over_budget_user(monkeypatch):
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = FakeQuotaRepository(
        policies=[_policy(100, mode=ENFORCEMENT_HARD, scope=SCOPE_INDIVIDUAL)],
        usage_by_user={
            "user-a": SandboxUsage(cpu_hours=10, resets_at=RESET),
            "user-b": SandboxUsage(cpu_hours=120, resets_at=RESET),
        },
    )
    wire_service(monkeypatch, repo)
    manager, _ = make_manager(FakeBackend())
    manager._reconciler = _reconciler_with(
        {"sandbox-a": _live_row("user-a"), "sandbox-b": _live_row("user-b")}
    )
    destroyed = _record_destroys(manager)

    await manager._enforce_hard_quota()

    assert destroyed == ["sandbox-b"]


@pytest.mark.asyncio
async def test_hard_individual_mode_does_not_punish_unattributed_rows(monkeypatch):
    """One live row with no creator must not condemn every member's sandbox.

    An individual pool queried without a user id sums the whole organization,
    so acting on that result would destroy sandboxes belonging to members who
    are under their own cap. The sweep must skip that pass instead.
    """
    configure_settings(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = FakeQuotaRepository(
        policies=[_policy(100, mode=ENFORCEMENT_HARD, scope=SCOPE_INDIVIDUAL)],
        usage_by_user={
            "user-a": SandboxUsage(cpu_hours=10, resets_at=RESET),
            None: SandboxUsage(cpu_hours=120, resets_at=RESET),
        },
    )
    wire_service(monkeypatch, repo)
    manager, _ = make_manager(FakeBackend())
    manager._reconciler = _reconciler_with(
        {"sandbox-a": _live_row("user-a"), "sandbox-orphan": _live_row(None)}
    )
    destroyed = _record_destroys(manager)

    await manager._enforce_hard_quota()

    assert destroyed == []


# ---------------------------------------------------------------------------
# Daemon: the lifecycle carries the refusal for the dispatch site
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifecycle_carries_quota_refusal_meta(monkeypatch):
    from daemon.sandbox import lifecycle

    monkeypatch.setattr(
        "lucent.settings.sandboxes_enabled",
        lambda *, organization_id=None: True,
    )
    monkeypatch.setattr(
        "lucent.secrets.utils.validate_env_var_references", lambda *a, **k: None
    )

    async def _entitled(org_id):
        return None

    monkeypatch.setattr(lifecycle, "_sandbox_entitlement_failure", _entitled)

    class _Runtime:
        def log(self, *args, **kwargs):
            pass

        def set_current_user(self, user):
            pass

        async def get_secret_provider(self):
            return object()

        async def resolve_secret_env_vars(self, env, provider):
            return dict(env or {})

    monkeypatch.setattr(lifecycle, "runtime", _Runtime())

    refusal = SandboxQuotaExceeded(
        used_cpu_hours=120,
        limit_cpu_hours=100,
        scope="org",
        mode=ENFORCEMENT_BLOCK_NEW,
        resets_at=RESET,
        organization_id="org",
    )

    class _Manager:
        async def get_or_create_for_request(self, config, *, sequence_order):
            raise refusal

    monkeypatch.setattr(
        "lucent.sandbox.manager.get_sandbox_manager", lambda: _Manager()
    )

    sandbox_id, config, failure, reused = await lifecycle._create_task_sandbox(
        object(),
        "task-quota-1",
        {},
        requesting_user_id="user-a",
        org_id="org",
    )

    assert sandbox_id is None
    assert config is None
    assert reused is False
    assert failure["stage"] == "sandbox_quota_exceeded"
    assert failure["error_code"] == "sandbox_limit_exceeded"
    assert failure["used_cpu_hours"] == 120
    assert failure["limit_cpu_hours"] == 100
    assert failure["scope"] == "org"
    assert failure["mode"] == ENFORCEMENT_BLOCK_NEW
    assert failure["resets_at"] == "2027-01-01T00:00:00Z"
    assert "120.0 of 100.0" in failure["detail"]


# ---------------------------------------------------------------------------
# API: 403 plus the stable error-code header
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_refusal_maps_to_403_with_error_code_header():
    import json

    from starlette.requests import Request

    from lucent.api.app import create_app

    app = create_app()
    handler = app.exception_handlers[SandboxQuotaExceeded]
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/sandboxes",
            "raw_path": b"/api/sandboxes",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"accept", b"application/json")],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
    )
    exc = SandboxQuotaExceeded(
        used_cpu_hours=120,
        limit_cpu_hours=100,
        scope="org",
        mode=ENFORCEMENT_BLOCK_NEW,
        resets_at=RESET,
    )

    response = await handler(request, exc)

    assert response.status_code == 403
    assert response.headers["x-lucent-error-code"] == "sandbox_limit_exceeded"
    body = json.loads(response.body)
    assert body["used_cpu_hours"] == 120
    assert body["limit_cpu_hours"] == 100
    assert body["resets_at"] == "2027-01-01T00:00:00Z"
    assert "120.0 of 100.0" in body["detail"]
