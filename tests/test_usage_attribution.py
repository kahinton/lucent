"""Per-user and per-template attribution of resource-usage ledger rows.

These are integration tests against real Postgres. The durable contract they
pin down:

* the ledger row carries the acting member (and, for a template launch, the
  template) snapshotted from the *sandbox row* — not from the teardown
  process's memory, so a sweeper in another worker or after a restart still
  attributes correctly;
* every creation path that builds a ``SandboxConfig`` with
  ``requesting_user_id``/``template_id`` lands that attribution on the row;
* a sandbox reused across users keeps the **original owner's** attribution and
  the reuse is logged rather than silently charging the wrong person;
* a close with no member records NULL (org-only), does not crash, and warns
  when the organization actually meters individuals.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio

from lucent.api.deps import CurrentUser
from lucent.api.routers import sandboxes as api_sandboxes
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.resource_usage import ResourceUsageRepository
from lucent.db.sandbox import SandboxRepository
from lucent.db.sandbox_quota import SandboxQuotaRepository
from lucent.db.sandbox_template import SandboxTemplateRepository
from lucent.sandbox.manager import SandboxManager
from lucent.sandbox.models import SandboxConfig, SandboxInfo, SandboxStatus
from lucent.services.usage import record_managed_tool_usage

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def attribution_org(db_pool, delete_test_organizations):
    prefix = f"attr_{uuid4().hex[:8]}_"
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}org")
    yield org, prefix
    async with db_pool.acquire() as conn:
        # The ledger has no FK to organizations by design; clear it explicitly.
        await conn.execute(
            "DELETE FROM resource_usage_events WHERE organization_id = $1",
            org["id"],
        )
        await conn.execute(
            "DELETE FROM sandboxes WHERE organization_id = $1", org["id"]
        )
        await conn.execute(
            "DELETE FROM sandbox_templates WHERE organization_id = $1", org["id"]
        )
        await conn.execute(
            "DELETE FROM users WHERE external_id LIKE $1", f"{prefix}%"
        )
        await delete_test_organizations(conn, [f"{prefix}%"])


@pytest_asyncio.fixture
async def attribution_template(db_pool, attribution_org, member):
    user, org, prefix = member
    return (
        await SandboxTemplateRepository(db_pool).create(
            name=f"{prefix}template",
            organization_id=str(org["id"]),
            description="attribution test template",
            image="python:3.12-slim",
            created_by=str(user["id"]),
        ),
        org,
        prefix,
    )


@pytest_asyncio.fixture
async def member(db_pool, attribution_org):
    org, prefix = attribution_org
    return (
        await UserRepository(db_pool).create(
            external_id=f"{prefix}member",
            provider="local",
            organization_id=org["id"],
            email=f"{prefix}member@test.com",
            display_name="Attribution Member",
            role="member",
        ),
        org,
        prefix,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _insert_sandbox(
    pool,
    org_id: str,
    *,
    created_by: str | None,
    template_id: str | None = None,
    config: dict | None = None,
    status: str = "stopped",
) -> dict:
    """Persist a sandbox the way every creation path eventually does."""
    sandbox_id = str(uuid4())
    payload = {
        "cpu_limit": 2.0,
        "memory_limit": "2g",
        "disk_limit": "10g",
        "name": "attribution-sandbox",
    }
    payload.update(config or {})
    return await SandboxRepository(pool).create(
        id=sandbox_id,
        name=payload["name"],
        status=status,
        image="python:3.12-slim",
        config=payload,
        organization_id=org_id,
        created_by=created_by,
        template_id=template_id,
    )


async def _close_through_manager(pool, sandbox_id: str) -> None:
    """Close usage the way teardown does: read the row, not a live object."""
    manager = SandboxManager(backend=object())  # backend unused by _record_usage

    # _record_usage lazily resolves get_pool() and then reads the sandbox row;
    # point the repository at this fixture's pool.
    async def _repo():
        return SandboxRepository(pool)

    manager._repo = _repo
    await manager._record_usage(sandbox_id, outcome="destroyed")


def _ledger_row(rows: list[dict], sandbox_id: str) -> dict:
    matches = [r for r in rows if str(r.get("sandbox_id")) == sandbox_id]
    assert matches, f"no ledger row for sandbox {sandbox_id}"
    return matches[0]


# ---------------------------------------------------------------------------
# The repository persists attribution from the config every path builds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repository_persists_user_and_template_from_config(
    db_pool, member, attribution_template
):
    """A caller that only sets SandboxConfig fields cannot lose attribution."""
    user, org, _prefix = member
    template, _t_org, _t_prefix = attribution_template
    template_id = str(template["id"])
    row = await SandboxRepository(db_pool).create(
        id=str(uuid4()),
        name="config-only",
        status="stopped",
        config={
            "requesting_user_id": str(user["id"]),
            "template_id": template_id,
            "cpu_limit": 1.0,
            "memory_limit": "1g",
            "disk_limit": "1g",
            "name": "config-only",
        },
        organization_id=str(org["id"]),
    )
    assert str(row["created_by"]) == str(user["id"])
    assert str(row["template_id"]) == template_id


@pytest.mark.asyncio
async def test_api_create_route_pipes_caller_into_config(member):
    """The API creation route is one of the entry points that must supply a user."""
    user, org, _prefix = member
    current = CurrentUser(
        id=user["id"],
        organization_id=org["id"],
        role="member",
        email=user.get("email"),
        display_name=user.get("display_name"),
    )
    manager = AsyncMock()
    manager.create.return_value = SandboxInfo(
        id=str(uuid4()),
        name="api-sandbox",
        status=SandboxStatus.READY,
        config=SandboxConfig(),
    )
    with (
        patch.object(
            api_sandboxes, "_require_sandboxes_enabled", new=AsyncMock()
        ),
        patch.object(api_sandboxes, "SecretRegistry") as registry,
        patch.object(
            api_sandboxes,
            "resolve_env_vars",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            api_sandboxes, "get_sandbox_manager", return_value=manager
        ),
    ):
        registry.get.return_value = AsyncMock()
        await api_sandboxes.create_sandbox(
            api_sandboxes.SandboxCreateRequest(name="api-sandbox"), current
        )

    config = manager.create.call_args[0][0]
    assert config.requesting_user_id == str(user["id"])
    assert config.template_id is None


@pytest.mark.asyncio
async def test_daemon_task_sandbox_config_carries_user_and_template(monkeypatch):
    """The daemon dispatch path supplies the task's requesting user + template."""
    from daemon.sandbox import lifecycle

    user_id = str(uuid4())
    template_id = str(uuid4())
    org_id = str(uuid4())
    captured: dict = {}

    class FakeManager:
        async def get_or_create_for_request(self, config, *, sequence_order):
            captured["config"] = config
            return (
                SandboxInfo(
                    id=str(uuid4()),
                    name="task-sandbox",
                    status=SandboxStatus.READY,
                    config=config,
                ),
                False,
            )

    fake_runtime = SimpleNamespace(
        get_secret_provider=AsyncMock(return_value=None),
        set_current_user=lambda _user: None,
        resolve_secret_env_vars=AsyncMock(return_value={}),
        log=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(lifecycle, "runtime", fake_runtime)
    monkeypatch.setattr(
        lifecycle,
        "_sandbox_entitlement_failure",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "lucent.sandbox.manager.get_sandbox_manager", lambda: FakeManager()
    )

    sandbox_id, config, failure, reused = await lifecycle._create_task_sandbox(
        None,
        "task-attribution",
        {"env_vars": {}},
        requesting_user_id=user_id,
        org_id=org_id,
        sandbox_template_id=template_id,
    )

    assert sandbox_id is not None
    assert failure is None
    assert reused is False
    assert config.requesting_user_id == user_id
    assert config.template_id == template_id
    assert captured["config"] is config


# ---------------------------------------------------------------------------
# Every creation shape reaches the ledger with the same attribution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_attributes_api_web_and_daemon_creation_shapes(
    db_pool, member, attribution_template
):
    """Interactive, task and managed-tool sandboxes all keep their member."""
    user, org, _prefix = member
    template, _t_org, _t_prefix = attribution_template
    user_id = str(user["id"])
    template_id = str(template["id"])
    org_id = str(org["id"])

    shapes = {
        # web / API interactive launch (template-backed)
        "interactive": {
            "created_by": user_id,
            "template_id": template_id,
            "config": {"requesting_user_id": user_id, "template_id": template_id},
        },
        # daemon agent task in a template-backed sandbox
        "task": {
            "created_by": user_id,
            "template_id": template_id,
            "config": {
                "requesting_user_id": user_id,
                "template_id": template_id,
                "task_id": str(uuid4()),
                "request_id": str(uuid4()),
            },
        },
        # managed-tool sandbox (bridge task id, no template)
        "managed_tool": {
            "created_by": user_id,
            "template_id": None,
            "config": {
                "requesting_user_id": user_id,
                "task_id": str(uuid4()),
                "name": "managed-tool-my-tool",
            },
        },
    }

    sandbox_ids: dict[str, str] = {}
    for label, shape in shapes.items():
        row = await _insert_sandbox(
            db_pool,
            org_id,
            created_by=shape["created_by"],
            template_id=shape["template_id"],
            config=shape["config"],
        )
        sandbox_ids[label] = str(row["id"])
        await _close_through_manager(db_pool, str(row["id"]))

    rows = await ResourceUsageRepository(db_pool).list_events(org_id)
    for label in ("interactive", "task"):
        row = _ledger_row(rows, sandbox_ids[label])
        assert str(row["user_id"]) == user_id, label
        assert str(row["template_id"]) == template_id, label

    tool_row = _ledger_row(rows, sandbox_ids["managed_tool"])
    assert str(tool_row["user_id"]) == user_id
    assert tool_row["template_id"] is None


@pytest.mark.asyncio
async def test_managed_tool_invocation_row_carries_invoking_user(db_pool, member):
    """The per-invocation row is attributable without the operational run row."""
    user, org, _prefix = member
    run_id = str(uuid4())
    await record_managed_tool_usage(
        db_pool,
        managed_tool_run_id=run_id,
        tool_id=None,
        organization_id=str(org["id"]),
        started_at=datetime.now(UTC) - timedelta(seconds=2),
        user_id=str(user["id"]),
    )

    rows = await ResourceUsageRepository(db_pool).list_events(str(org["id"]))
    row = next(r for r in rows if str(r["managed_tool_run_id"]) == run_id)
    assert str(row["user_id"]) == str(user["id"])


# ---------------------------------------------------------------------------
# Reuse across users: original owner keeps the interval, reuse is logged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reuse_across_users_keeps_original_owner_and_logs(
    db_pool, member, monkeypatch, caplog
):
    user_a, org, _prefix = member
    user_b = await UserRepository(db_pool).create(
        external_id=f"attr_{uuid4().hex[:8]}_member_b",
        provider="local",
        organization_id=org["id"],
        email=f"attr_{uuid4().hex[:8]}_b@test.com",
        display_name="Second Member",
        role="member",
    )
    row = await _insert_sandbox(
        db_pool, str(org["id"]), created_by=str(user_a["id"]), status="ready"
    )
    sandbox_id = str(row["id"])

    manager = SandboxManager(backend=object())

    async def fake_repo():
        class _Repo:
            async def find_reusable_for_request(self, **_kw):
                return row

            async def create(self, _config):  # pragma: no cover - must not run
                raise AssertionError("reuse should not create a new sandbox")

        return _Repo()

    async def fake_live(_sandbox_id):
        return SandboxInfo(
            id=sandbox_id,
            name=row["name"],
            status=SandboxStatus.READY,
            config=SandboxConfig(organization_id=str(org["id"])),
        )

    async def fake_rebind(_sandbox_id, _config):
        return True

    monkeypatch.setattr(manager, "_repo", fake_repo)
    monkeypatch.setattr(manager, "get_live", fake_live)
    monkeypatch.setattr(manager, "_rebind_bridge_for_task", fake_rebind)

    config_b = SandboxConfig(
        request_id=row.get("request_id") or str(uuid4()),
        organization_id=str(org["id"]),
        requesting_user_id=str(user_b["id"]),
        reuse_within_request=True,
        reuse_key="reuse-key",
    )
    caplog.set_level(logging.WARNING)
    info, reused = await manager.get_or_create_for_request(config_b, sequence_order=2)
    assert reused is True
    assert info.id == sandbox_id
    assert any(
        "reused by user" in record.getMessage() for record in caplog.records
    ), [r.getMessage() for r in caplog.records]

    # Teardown attributes from the row it reads back, which still names user A.
    await _close_through_manager(db_pool, sandbox_id)
    rows = await ResourceUsageRepository(db_pool).list_events(str(org["id"]))
    ledger = _ledger_row(rows, sandbox_id)
    assert str(ledger["user_id"]) == str(user_a["id"])
    assert str(ledger["user_id"]) != str(user_b["id"])


# ---------------------------------------------------------------------------
# A path that cannot supply a member: NULL, no crash, warned when it matters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_without_member_records_null_and_does_not_crash(
    db_pool, member
):
    _user, org, _prefix = member
    row = await _insert_sandbox(
        db_pool, str(org["id"]), created_by=None, status="destroyed"
    )
    await _close_through_manager(db_pool, str(row["id"]))

    rows = await ResourceUsageRepository(db_pool).list_events(str(org["id"]))
    ledger = _ledger_row(rows, str(row["id"]))
    assert ledger["user_id"] is None


@pytest.mark.asyncio
async def test_unattributed_close_warns_when_per_user_policy_is_active(
    db_pool, member, caplog
):
    _user, org, _prefix = member
    await SandboxQuotaRepository(db_pool).create_policy(
        str(org["id"]),
        monthly_cpu_hours_limit=10.0,
        scope_mode="individual",
    )
    row = await _insert_sandbox(
        db_pool, str(org["id"]), created_by=None, status="destroyed"
    )

    caplog.set_level(logging.WARNING)
    await _close_through_manager(db_pool, str(row["id"]))

    messages = [r.getMessage() for r in caplog.records]
    assert any("org-only" in message for message in messages), messages
    rows = await ResourceUsageRepository(db_pool).list_events(str(org["id"]))
    ledger = _ledger_row(rows, str(row["id"]))
    assert ledger["user_id"] is None
