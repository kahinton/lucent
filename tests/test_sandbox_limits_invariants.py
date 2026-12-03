"""Acceptance tests for the ten sandbox-compute-limit invariants (decisions §4).

Each test is named for the invariant it proves, so a failure points at the
requirement rather than at an implementation detail. Together with the
dedicated double-count proof this file is meant to exist forever: these are the
properties that make a monthly compute cap trustworthy, not the specific shapes
of the code that currently satisfy them.

Database-backed cases request ``db_pool`` and are auto-marked ``integration`` by
``tests/conftest.py``'s fixture-graph classifier. Run them with:

    pytest tests/test_sandbox_limits_invariants.py -q
    pytest tests/test_sandbox_limits_invariants.py -m integration -q
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from lucent.db import OrganizationRepository, UserRepository
from lucent.db.resource_usage import ResourceUsageRepository
from lucent.db.sandbox import SandboxRepository
from lucent.db.sandbox_quota import (
    COMPUTE_RESOURCE_TYPES,
    ENFORCEMENT_BLOCK_NEW,
    ENFORCEMENT_OFF,
    SCOPE_GLOBAL,
    QuotaAssignment,
    ResolvedPolicy,
    SandboxQuotaPolicy,
    SandboxQuotaRepository,
    SandboxUsage,
)
from lucent.sandbox.manager import SandboxManager
from lucent.sandbox.models import SandboxConfig, SandboxStatus
from lucent.services.sandbox_quota import SandboxLimitService, SandboxQuotaExceeded
from lucent.services.sandbox_reconcile import SandboxReconciler

ROOT = Path(__file__).resolve().parents[1]
RESET = datetime(2027, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _not_infrastructure(monkeypatch):
    """Keep the entitlement lookup off the database unless a test overrides it."""

    async def _false(pool, organization_id):
        return False

    monkeypatch.setattr(
        "lucent.services.entitlements.is_infrastructure_organization", _false
    )


# ---------------------------------------------------------------------------
# Fakes and helpers (unit invariants)
# ---------------------------------------------------------------------------


class _FakeQuotaRepository:
    """Records every call so "zero queries" and "one probe" are assertable."""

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


class _FakeBackend:
    def __init__(self) -> None:
        self.created: list[SandboxConfig] = []

    async def create(self, config: SandboxConfig):
        from lucent.sandbox.models import SandboxInfo

        self.created.append(config)
        return SandboxInfo(
            id=str(uuid4()),
            name=config.name or "test-sandbox",
            status=SandboxStatus.READY,
            config=config,
            ready_at=datetime.now(UTC),
        )


class _FakeSandboxRepository:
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
) -> ResolvedPolicy:
    policy = SandboxQuotaPolicy(
        id=str(uuid4()),
        organization_id="org",
        scope_mode=scope,
        monthly_cpu_hours_limit=limit,
        enforcement_mode=mode,
        warn_percent=None,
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


def _configure(
    monkeypatch,
    *,
    enabled: bool = True,
    mode: str = ENFORCEMENT_BLOCK_NEW,
    fail_closed: bool = False,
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
        lambda *, organization_id=None: 80,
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


def _wire_service(monkeypatch, repo: _FakeQuotaRepository) -> SandboxLimitService:
    service = SandboxLimitService(repository=repo)

    async def _get(pool=None):
        return service

    monkeypatch.setattr(
        "lucent.services.sandbox_quota.get_sandbox_limit_service", _get
    )
    return service


def _make_manager():
    manager = SandboxManager.__new__(SandboxManager)
    manager._backend = _FakeBackend()
    manager._sandbox_bridge_api_keys = {}
    manager._last_activity = {}
    manager._idle_timeout_config = {}
    manager._credential_expiry = {}
    manager._cleanup_tasks = {}
    manager._idle_sweep_task = None
    manager._reconciler = None
    manager._reconcile_enabled = False
    repo = _FakeSandboxRepository()

    async def _repo():
        return repo

    manager._repo = _repo
    manager._ensure_idle_sweep = lambda: None
    return manager, repo, manager._backend


def _config() -> SandboxConfig:
    return SandboxConfig(
        organization_id="org",
        requesting_user_id="user-a",
        cpu_limit=2.0,
        timeout_seconds=0,
        idle_timeout_seconds=0,
    )


class _CallCollector(ast.NodeVisitor):
    """Collect calls together with the function that encloses them."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.calls: list[tuple[str, str, int]] = []

    def _visit_function(self, node):
        self.stack.append(node.name)
        try:
            self.generic_visit(node)
        finally:
            self.stack.pop()

    def visit_FunctionDef(self, node):
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node):
        self._visit_function(node)

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        try:
            self.generic_visit(node)
        finally:
            self.stack.pop()

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Attribute):
            name = func.attr
        elif isinstance(func, ast.Name):
            name = func.id
        else:
            name = None
        if name:
            self.calls.append((name, self.stack[-1] if self.stack else "<module>", node.lineno))
        self.generic_visit(node)


def _production_python_files() -> list[Path]:
    files: list[Path] = []
    for base in (ROOT / "src" / "lucent", ROOT / "daemon"):
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            files.append(path)
    return files


def _calls_by_file() -> dict[str, set[tuple[str, str]]]:
    calls: dict[str, set[tuple[str, str]]] = {}
    for path in _production_python_files():
        collector = _CallCollector()
        collector.visit(ast.parse(path.read_text(encoding="utf-8")))
        relative = str(path.relative_to(ROOT))
        for name, enclosing, _lineno in collector.calls:
            calls.setdefault(name, set()).add((relative, enclosing))
    return calls


# ---------------------------------------------------------------------------
# Invariant 1: single meter, single close path
# ---------------------------------------------------------------------------


def test_invariant_1_single_meter_and_single_close_path():
    """One ledger writer, reached only from teardown; no partial-row writer."""
    files = _production_python_files()

    # The ledger has exactly one INSERT site. A second writer would be a second
    # meter, and the two could disagree.
    insert_files = {
        str(path.relative_to(ROOT))
        for path in files
        if "INSERT INTO resource_usage_events" in path.read_text(encoding="utf-8")
    }
    assert insert_files == {"src/lucent/db/resource_usage.py"}

    calls = _calls_by_file()

    # Every production interval write goes through ResourceUsageRepository.
    # The admin backfill is a repair of already-closed rows (it reconstructs
    # ended intervals), not an ongoing partial-row meter.
    assert calls["record_interval"] == {
        ("src/lucent/services/usage.py", "record_sandbox_usage"),
        ("src/lucent/services/usage.py", "record_managed_tool_usage"),
        ("src/lucent/services/usage.py", "backfill_from_sandboxes"),
        ("src/lucent/services/sandbox_reconcile.py", "_destroy_orphan"),
    }

    # The only *sandbox interval* closes are teardown (_record_usage) and the
    # reconciliation sweep's stale-row close.
    assert calls["record_sandbox_usage"] == {
        ("src/lucent/sandbox/manager.py", "_record_usage"),
        ("src/lucent/services/sandbox_reconcile.py", "_close_stale"),
    }

    # _record_usage itself is reachable only from the two teardown paths.
    assert calls["_record_usage"] == {
        ("src/lucent/sandbox/manager.py", "stop"),
        ("src/lucent/sandbox/manager.py", "destroy"),
    }

    # First-close-wins is encoded in SQL; a periodic partial-row updater would
    # have to extend the interval, and that clause does not exist.
    ledger_source = (ROOT / "src/lucent/db/resource_usage.py").read_text(
        encoding="utf-8"
    )
    assert "LEAST(EXCLUDED.ended_at, resource_usage_events.ended_at)" in ledger_source
    assert "GREATEST(EXCLUDED.ended_at" not in ledger_source


# ---------------------------------------------------------------------------
# Database fixture for the closure/reconciliation invariants
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def limits_env(db_pool, delete_test_organizations):
    prefix = f"inv_{uuid4().hex[:8]}_"
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}org")
    user = await UserRepository(db_pool).create(
        external_id=f"{prefix}user",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}user@test.com",
        display_name="Invariant User",
        role="member",
    )
    env = {"pool": db_pool, "org": org, "user": user, "prefix": prefix, "sandbox_ids": []}
    yield env
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM resource_usage_events WHERE organization_id = $1",
            UUID(str(org["id"])),
        )
        await conn.execute(
            "DELETE FROM sandboxes WHERE organization_id = $1", UUID(str(org["id"]))
        )
        await delete_test_organizations(conn, [f"{prefix}%"])


async def _insert_sandbox(
    pool,
    org_id,
    user_id,
    *,
    created_at: datetime | None = None,
    status: str = "ready",
    cpu_limit: float = 2.0,
    sandbox_id: str | None = None,
) -> str:
    """Insert an operational sandbox row the way every creation path does."""
    sid = sandbox_id or str(uuid4())
    config = {
        "cpu_limit": cpu_limit,
        "memory_limit": "512m",
        "disk_limit": "1g",
        "name": f"inv-{sid[:8]}",
    }
    await pool.execute(
        """
        INSERT INTO sandboxes
            (id, name, status, image, config, organization_id, created_by, created_at)
        VALUES ($1, $2, $3, 'python:3.12-slim', $4::jsonb, $5, $6, $7)
        """,
        UUID(sid),
        f"inv-{sid[:8]}",
        status,
        config,
        UUID(str(org_id)),
        UUID(str(user_id)),
        created_at or datetime.now(UTC),
    )
    return sid


def _fresh_manager(pool) -> SandboxManager:
    """A manager with the empty in-memory maps a restarted process has."""
    manager = SandboxManager(backend=object())  # backend unused by _record_usage

    async def _repo():
        return SandboxRepository(pool)

    manager._repo = _repo
    return manager


async def _ledger_rows(pool, sandbox_id: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT sandbox_id, started_at, ended_at, duration_seconds, cpu_limit,
               outcome, user_id
        FROM resource_usage_events
        WHERE sandbox_id = $1
        """,
        sandbox_id,
    )
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Invariant 2: idempotent close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_2_idempotent_close_is_byte_identical(db_pool, limits_env):
    """Closing twice — including after a restart — cannot change the interval."""
    env = limits_env
    created_at = datetime.now(UTC) - timedelta(minutes=30)
    sandbox_id = await _insert_sandbox(
        db_pool, env["org"]["id"], env["user"]["id"], created_at=created_at
    )
    env["sandbox_ids"].append(sandbox_id)

    await _fresh_manager(db_pool)._record_usage(sandbox_id, outcome="destroyed")
    first = (await _ledger_rows(db_pool, sandbox_id))[0]

    # A simulated restart: a brand-new manager sees none of the first close's
    # process state. A later teardown must still leave the interval untouched.
    restarted = _fresh_manager(db_pool)
    assert restarted._last_activity == {}
    assert restarted._idle_timeout_config == {}
    await restarted._record_usage(sandbox_id, outcome="destroyed")
    rows = await _ledger_rows(db_pool, sandbox_id)

    assert len(rows) == 1
    second = rows[0]
    assert second["started_at"] == first["started_at"]
    assert second["ended_at"].isoformat() == first["ended_at"].isoformat()
    assert second["duration_seconds"] == first["duration_seconds"]
    assert second["outcome"] == first["outcome"]


# ---------------------------------------------------------------------------
# Invariant 3: no double-charge across a restart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_3_start_time_comes_from_the_database_row(db_pool, limits_env):
    """With all process memory cleared, the duration is still the DB interval."""
    env = limits_env
    created_at = datetime.now(UTC) - timedelta(seconds=3600)
    sandbox_id = await _insert_sandbox(
        db_pool, env["org"]["id"], env["user"]["id"], created_at=created_at
    )
    env["sandbox_ids"].append(sandbox_id)

    manager = _fresh_manager(db_pool)
    # Deliberately break any process-memory start: after a restart these maps
    # are empty, and the ledger close must still know when the run began.
    manager._last_activity.clear()
    manager._idle_timeout_config.clear()
    manager._credential_expiry.clear()
    assert manager._last_activity == {}

    await manager._record_usage(sandbox_id, outcome="destroyed")
    row = (await _ledger_rows(db_pool, sandbox_id))[0]

    assert row["started_at"] == created_at
    assert 3598 <= row["duration_seconds"] <= 3602
    assert row["cpu_limit"] == 2.0

    usage = await SandboxQuotaRepository(db_pool).usage_for_month(
        env["org"]["id"], None, SCOPE_GLOBAL, "UTC"
    )
    assert usage.intervals == 1
    assert usage.cpu_hours == pytest.approx(2.0, abs=0.01)


# ---------------------------------------------------------------------------
# Invariant 4: fail-open, configurable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_4_fail_open_by_default_and_fail_closed_when_set(monkeypatch):
    repo = _FakeQuotaRepository(error=RuntimeError("database down"))

    _configure(monkeypatch, enabled=True, fail_closed=False)
    open_result = await SandboxLimitService(repository=repo).admission_check(
        "org", "user", 1.0
    )
    assert open_result.allowed is True
    assert "failing open" in open_result.reason

    _configure(monkeypatch, enabled=True, fail_closed=True)
    closed_result = await SandboxLimitService(repository=repo).admission_check(
        "org", "user", 1.0
    )
    assert closed_result.allowed is False
    assert closed_result.fail_closed is True


# ---------------------------------------------------------------------------
# Invariant 5: bounded overshoot, settled afterwards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_5_concurrent_creates_overshoot_then_settlement_settles(
    monkeypatch,
):
    """Admission is a snapshot; the ledger total is correct after both runs close."""
    _configure(monkeypatch, enabled=True, mode=ENFORCEMENT_BLOCK_NEW)
    repo = _FakeQuotaRepository(
        policies=[_policy(10)], usage=SandboxUsage(cpu_hours=9.5)
    )
    service = SandboxLimitService(repository=repo)

    first, second = await asyncio.gather(
        service.admission_check("org", "user", 1.0),
        service.admission_check("org", "user", 1.0),
    )
    # Both read the same 9.5 CPU-hour snapshot and both pass: a bounded
    # overshoot of at most the concurrent in-flight reservations.
    assert first.allowed is True
    assert second.allowed is True
    assert first.used == 9.5
    assert second.used == 9.5

    # Both runs finish and are closed into the ledger. The next admission sees
    # both intervals, so the total is correct and the cap holds again.
    repo.usage = SandboxUsage(cpu_hours=11.0, resets_at=RESET)
    settled = await service.admission_check("org", "user", 1.0)
    assert settled.allowed is False
    assert settled.used == 11.0
    assert settled.limit == 10.0


# ---------------------------------------------------------------------------
# Invariant 6: legible refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_6_refusal_is_403_and_a_complete_task_event(monkeypatch):
    """403 + error-code header at the API, and used/limit/scope/mode/reset on the task."""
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
    assert body["scope"] == "org"
    assert body["mode"] == ENFORCEMENT_BLOCK_NEW
    assert body["resets_at"] == "2027-01-01T00:00:00Z"

    # The task timeline must carry the same figures, not a bare "forbidden".
    from daemon.dispatch import script_executor as executor

    events: list[dict] = []
    failures: list[tuple] = []

    class _RequestAPI:
        @staticmethod
        async def add_event(task_id, event_type, detail=None, metadata=None):
            events.append(
                {
                    "task_id": task_id,
                    "type": event_type,
                    "detail": detail,
                    "metadata": metadata,
                }
            )

    class _Runtime:
        RequestAPI = _RequestAPI

        def log(self, *args, **kwargs):
            pass

    async def _resolve_env(*args, **kwargs):
        return {}

    async def _no_payload(*args, **kwargs):
        return None

    async def _revoke(*args, **kwargs):
        return None

    monkeypatch.setattr(executor, "runtime", _Runtime())
    monkeypatch.setattr(executor, "_resolve_script_env", _resolve_env)
    monkeypatch.setattr(executor, "_fetch_trigger_payload", _no_payload)
    monkeypatch.setattr(executor, "_revoke_script_tool_key", _revoke)

    failure_meta = {
        "stage": "sandbox_quota_exceeded",
        "detail": str(exc),
        "error_code": exc.code,
        "used_cpu_hours": 120,
        "limit_cpu_hours": 100,
        "scope": "org",
        "mode": ENFORCEMENT_BLOCK_NEW,
        "resets_at": exc.resets_at_iso,
    }

    class _Daemon:
        async def _create_task_sandbox(self, *args, **kwargs):
            return None, None, failure_meta, False

    async def _on_complete(*args, **kwargs):
        raise AssertionError("a refused create must not complete")

    async def _on_fail(task_id, detail):
        failures.append((task_id, detail))

    await executor.run_script_task(
        daemon=_Daemon(),
        task={"id": "11111111-1111-1111-1111-111111111111"},
        execution_config={"source": "inline", "script": "echo hi"},
        sandbox_config={},
        org_id="org",
        request_id=None,
        requesting_user_id="user-a",
        on_complete=_on_complete,
        on_fail=_on_fail,
    )

    assert failures == [("11111111-1111-1111-1111-111111111111", str(exc))]
    quota_events = [event for event in events if event["type"] == "sandbox_quota_exceeded"]
    assert len(quota_events) == 1
    metadata = quota_events[0]["metadata"]
    assert metadata["used_cpu_hours"] == 120
    assert metadata["limit_cpu_hours"] == 100
    assert metadata["scope"] == "org"
    assert metadata["mode"] == ENFORCEMENT_BLOCK_NEW
    assert metadata["resets_at"] == "2027-01-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Invariant 7: reconciliation is idempotent and concurrency-safe
# ---------------------------------------------------------------------------


class _EmptyBackend:
    async def list_all(self):
        return []

    async def destroy(self, sandbox_id: str):
        raise AssertionError(f"no orphan should be destroyed, got {sandbox_id}")


@pytest.mark.asyncio
async def test_invariant_7_reconcile_is_idempotent_and_concurrency_safe(
    db_pool, limits_env
):
    env = limits_env
    now = datetime.now(UTC)
    older = now - timedelta(days=30)

    # Sequential idempotency: the second sweep must change nothing.
    sequential_ids = [
        await _insert_sandbox(
            db_pool, env["org"]["id"], env["user"]["id"], created_at=older
        )
        for _ in range(2)
    ]
    env["sandbox_ids"].extend(sequential_ids)
    first = await SandboxReconciler(_EmptyBackend()).reconcile()
    assert first.ok is True
    assert first.closed_count == 2
    second = await SandboxReconciler(_EmptyBackend()).reconcile()
    assert second.ok is True
    assert second.closed_count == 0
    for sandbox_id in sequential_ids:
        rows = await _ledger_rows(db_pool, sandbox_id)
        assert len(rows) == 1
        assert rows[0]["duration_seconds"] == 0

    # Concurrency: two sweeps from two connections, one row per sandbox.
    concurrent_ids = [
        await _insert_sandbox(
            db_pool, env["org"]["id"], env["user"]["id"], created_at=older
        )
        for _ in range(2)
    ]
    env["sandbox_ids"].extend(concurrent_ids)
    results = await asyncio.gather(
        SandboxReconciler(_EmptyBackend()).reconcile(),
        SandboxReconciler(_EmptyBackend()).reconcile(),
    )
    assert all(result.ok for result in results)
    assert sum(result.closed_count for result in results) == 2
    for sandbox_id in concurrent_ids:
        rows = await _ledger_rows(db_pool, sandbox_id)
        assert len(rows) == 1
        assert rows[0]["duration_seconds"] == 0


def test_invariant_7_reconcile_is_wired_at_startup_and_on_the_sweep():
    """Both processes reconcile at boot and keep reconciling on the sweep."""
    app_source = (ROOT / "src/lucent/api/app.py").read_text(encoding="utf-8")
    daemon_source = (ROOT / "daemon/daemon.py").read_text(encoding="utf-8")
    manager_source = (ROOT / "src/lucent/sandbox/manager.py").read_text(
        encoding="utf-8"
    )

    for source in (app_source, daemon_source):
        assert ".reconcile()" in source
        assert "start_background_sweep()" in source
    assert "if self._reconcile_enabled:" in manager_source
    assert "await self.reconcile()" in manager_source


# ---------------------------------------------------------------------------
# Invariant 8: infrastructure orgs are exempt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_8_infrastructure_organization_is_exempt(monkeypatch):
    _configure(monkeypatch, enabled=True)

    async def _true(pool, organization_id):
        return True

    monkeypatch.setattr(
        "lucent.services.entitlements.is_infrastructure_organization", _true
    )
    repo = _FakeQuotaRepository(
        policies=[_policy(1)], usage=SandboxUsage(cpu_hours=99)
    )

    result = await SandboxLimitService(repository=repo).admission_check(
        "__lucent_infra", "user", 1.0
    )

    assert result.allowed is True
    assert "infrastructure" in result.reason
    assert repo.calls == []  # exempt before any policy query


# ---------------------------------------------------------------------------
# Invariant 9: inert by default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_9_inert_by_default_makes_zero_quota_queries(monkeypatch):
    # Default install: enabled=false. No quota query runs at all and the create
    # behaves exactly as it did before the feature existed.
    _configure(monkeypatch, enabled=False)
    disabled_repo = _FakeQuotaRepository(policies=[_policy(1)])
    _wire_service(monkeypatch, disabled_repo)
    manager, sandbox_repo, backend = _make_manager()

    await manager.create(_config())

    assert len(backend.created) == 1
    assert len(sandbox_repo.created) == 1
    assert disabled_repo.calls == []

    # Enabled but with no policy rows: one cached existence probe, zero
    # consumption queries, and the same create behaviour.
    _configure(monkeypatch, enabled=True, ttl=60)
    no_policy_repo = _FakeQuotaRepository(has_policies_value=False)
    _wire_service(monkeypatch, no_policy_repo)
    manager2, sandbox_repo2, backend2 = _make_manager()

    await manager2.create(_config())
    await manager2.create(_config())

    assert len(backend2.created) == 2
    assert len(sandbox_repo2.created) == 2
    assert no_policy_repo.calls == [("has_policies", "org")]


# ---------------------------------------------------------------------------
# Invariant 10: rollback is a setting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invariant_10_rollback_is_only_a_setting(db_pool, limits_env, monkeypatch):
    env = limits_env
    org_id = env["org"]["id"]
    user_id = env["user"]["id"]

    repo = SandboxQuotaRepository(db_pool)
    policy = await repo.create_policy(org_id, monthly_cpu_hours_limit=1)
    await repo.assign(
        policy["id"], organization_id=org_id, principal_type="org"
    )
    started = datetime.now(UTC) - timedelta(hours=1)
    await ResourceUsageRepository(db_pool).record_interval(
        organization_id=org_id,
        organization_name="invariant",
        sandbox_id=str(uuid4()),
        started_at=started,
        ended_at=started + timedelta(hours=1),
        cpu_limit=5.0,
        source="task",
        outcome="destroyed",
    )

    service = SandboxLimitService(pool=db_pool)
    _configure(monkeypatch, enabled=True)
    service.invalidate()
    denied = await service.admission_check(org_id, user_id, 1.0)
    assert denied.allowed is False

    policies_before = await repo.list_policies(org_id)

    # Flip one setting: enforcement stops immediately, with the policy rows and
    # the schema untouched. No migration, no data edit.
    _configure(monkeypatch, enabled=False)
    allowed = await service.admission_check(org_id, user_id, 1.0)
    assert allowed.allowed is True
    assert allowed.mode == ENFORCEMENT_OFF

    policies_after = await repo.list_policies(org_id)
    assert [p["id"] for p in policies_before] == [p["id"] for p in policies_after]

    # Flipping it back restores enforcement against the same untouched rows.
    _configure(monkeypatch, enabled=True)
    service.invalidate()
    denied_again = await service.admission_check(org_id, user_id, 1.0)
    assert denied_again.allowed is False


# ---------------------------------------------------------------------------
# Task 0's double-count proof: this test must exist forever
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_managed_tool_cpu_seconds_are_counted_exactly_once(db_pool, limits_env):
    """One managed-tool invocation produces two ledger rows and one meter.

    The sandbox row carries the compute; the ``managed_tool_run`` row carries
    the invocation and has no cpu_limit. The production counting predicate must
    sum the first and ignore the second, so a single physical container bills
    exactly once. Removing the invocation row must not change the compute total.
    """
    env = limits_env
    org_id = env["org"]["id"]

    # The predicate is the single place the choice is made.
    assert COMPUTE_RESOURCE_TYPES == ("sandbox",)

    started = datetime.now(UTC) - timedelta(hours=2)
    ended = started + timedelta(hours=1)
    sandbox_id = str(uuid4())
    run_id = str(uuid4())
    ledger = ResourceUsageRepository(db_pool)

    # Exactly the pair a managed-tool invocation writes: the sandbox row with
    # cpu_limit=2 over one hour, and the invocation row with no compute.
    await ledger.record_interval(
        organization_id=org_id,
        organization_name="invariant",
        sandbox_id=sandbox_id,
        started_at=started,
        ended_at=ended,
        cpu_limit=2.0,
        source="managed_tool",
        outcome="destroyed",
    )
    await ledger.record_interval(
        organization_id=org_id,
        organization_name="invariant",
        managed_tool_run_id=run_id,
        started_at=started,
        ended_at=ended,
        source="managed_tool",
        outcome="completed",
    )

    repo = SandboxQuotaRepository(db_pool)
    usage = await repo.usage_for_month(org_id, None, SCOPE_GLOBAL, "UTC")

    assert usage.intervals == 1
    assert usage.duration_seconds == 3600
    assert usage.cpu_hours == pytest.approx(2.0)
    assert usage.cpu_hours != pytest.approx(4.0)

    invocation = await db_pool.fetchrow(
        """
        SELECT resource_type, cpu_limit
        FROM resource_usage_events
        WHERE managed_tool_run_id = $1
        """,
        UUID(run_id),
    )
    assert invocation["resource_type"] == "managed_tool_run"
    assert invocation["cpu_limit"] is None

    # The invocation row contributes nothing: dropping it leaves the compute
    # total byte-identical.
    await db_pool.execute(
        "DELETE FROM resource_usage_events WHERE managed_tool_run_id = $1",
        UUID(run_id),
    )
    again = await repo.usage_for_month(org_id, None, SCOPE_GLOBAL, "UTC")
    assert again.cpu_hours == usage.cpu_hours
    assert again.intervals == usage.intervals
    assert again.duration_seconds == usage.duration_seconds
