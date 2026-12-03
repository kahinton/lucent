"""Integration tests for the sandbox limits settings page and quota API.

Covers the two surfaces added for sandbox compute limits:

* ``GET /settings/sandbox-limits`` — admin only, shows monthly consumption, the
  policy form, assignments, active grants and a per-source breakdown.
* ``GET /api/sandboxes/quota`` — organization-scoped quota for any member.

Every case uses the isolated test database fixture; no live service is touched.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_session,
    set_user_password,
)
from lucent.db import ApiKeyRepository, OrganizationRepository, UserRepository
from lucent.db.resource_usage import ResourceUsageRepository
from lucent.db.sandbox_quota import (
    ENFORCEMENT_BLOCK_NEW,
    SCOPE_GLOBAL,
    SCOPE_INDIVIDUAL,
    SandboxQuotaRepository,
)

TEST_PASSWORD = "TestPass1"
CSRF_TOKEN = "test-csrf-token-set123"


def _client(session_token: str) -> httpx.AsyncClient:
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    client = httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: session_token, CSRF_COOKIE_NAME: CSRF_TOKEN},
    )
    client._csrf_token = CSRF_TOKEN  # type: ignore[attr-defined]
    return client


async def _create_user(db_pool, prefix: str, label: str, org_id, role: str) -> dict:
    user = await UserRepository(db_pool).create(
        external_id=f"{prefix}{label}",
        provider="basic",
        organization_id=org_id,
        email=f"{prefix}{label}@test.com",
        display_name=f"{prefix}{label}",
        role=role,
    )
    await set_user_password(db_pool, user["id"], TEST_PASSWORD)
    user["session_token"] = await create_session(db_pool, user["id"])
    return user


@pytest_asyncio.fixture
async def limits_env(db_pool, delete_test_organizations):
    """One organization with an admin, a member and a second member."""
    prefix = f"test_slw_{uuid4().hex[:8]}_"
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}org")
    admin = await _create_user(db_pool, prefix, "admin", org["id"], "admin")
    member = await _create_user(db_pool, prefix, "member", org["id"], "member")
    other = await _create_user(db_pool, prefix, "other", org["id"], "member")

    keys = ApiKeyRepository(db_pool)
    for index, user in enumerate((member, other)):
        _record, plain = await keys.create(
            user_id=user["id"],
            organization_id=org["id"],
            name=f"{prefix}key-{index}",
            scopes=["read", "write"],
        )
        user["api_key"] = plain

    yield {
        "org": org,
        "admin": admin,
        "member": member,
        "other": other,
        "prefix": prefix,
    }

    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM resource_usage_events WHERE organization_id = $1",
            UUID(str(org["id"])),
        )
        await conn.execute(
            "DELETE FROM users WHERE external_id LIKE $1", f"{prefix}%"
        )
        await delete_test_organizations(conn, [f"{prefix}%"])


@pytest_asyncio.fixture
async def admin_client(limits_env):
    async with _client(limits_env["admin"]["session_token"]) as client:
        yield client


@pytest_asyncio.fixture
async def member_client(limits_env):
    async with _client(limits_env["member"]["session_token"]) as client:
        yield client


@pytest_asyncio.fixture
async def api_client(db_pool):
    """A raw client: REST auth is API-key only, so tests send Bearer headers."""
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _bearer(user: dict) -> dict:
    return {"Authorization": f"Bearer {user['api_key']}"}


async def _record_usage(db_pool, org, *, user_id=None, cpu_hours=2.0, source="task"):
    """One closed one-hour interval: CPU-hours == cpu_limit * 1 hour."""
    now = datetime.now(UTC)
    return await ResourceUsageRepository(db_pool).record_interval(
        organization_id=org["id"],
        organization_name=org["name"],
        sandbox_id=str(uuid4()),
        started_at=now - timedelta(hours=1),
        ended_at=now,
        cpu_limit=cpu_hours,
        source=source,
        outcome="destroyed",
        user_id=user_id,
    )


async def _org_policy(db_pool, org, *, limit=8.0, scope=SCOPE_GLOBAL, warn=75):
    repo = SandboxQuotaRepository(db_pool)
    policy = await repo.create_policy(
        str(org["id"]),
        monthly_cpu_hours_limit=limit,
        scope_mode=scope,
        enforcement_mode=ENFORCEMENT_BLOCK_NEW,
        warn_percent=warn,
        month_timezone="UTC",
    )
    await repo.assign(
        policy["id"], organization_id=str(org["id"]), principal_type="org"
    )
    return policy


# ---------------------------------------------------------------------------
# Settings page
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_page_renders_policy_usage_grants_and_source_breakdown(
    admin_client, limits_env, db_pool
):
    org = limits_env["org"]
    member = limits_env["member"]
    policy = await _org_policy(db_pool, org, limit=8.0, warn=75)
    repo = SandboxQuotaRepository(db_pool)
    await repo.create_grant(
        str(org["id"]),
        cpu_hours=2.0,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        reason="release week",
    )
    await _record_usage(db_pool, org, user_id=member["id"], cpu_hours=2.0, source="task")

    response = await admin_client.get("/settings/sandbox-limits")

    assert response.status_code == 200
    body = response.text
    # Summary: 2 CPU-hours used against 8 + 2 granted = 10, i.e. 20%.
    assert "This month" in body
    assert "2.0" in body
    assert "10.0" in body
    assert "20.0%" in body
    assert "Sandbox intervals" in body
    # Policy and assignment surfaces.
    assert "8.0 CPU-hours / month" in body
    assert "Shared organization pool" in body
    assert "Everyone in the organization" in body
    assert "Active grants" in body
    assert "release week" in body
    # Per-source breakdown and the honesty note.
    assert "Usage by source" in body
    assert "Tasks" in body
    assert "About unattributed usage" in body
    assert "visible per person" in body
    assert policy["id"] in body
    # CSP: no inline event handlers.
    for handler in ("onclick=", "onchange=", "onsubmit=", "oninput="):
        assert handler not in body


@pytest.mark.asyncio
async def test_page_renders_inert_empty_state_without_policies(admin_client):
    response = await admin_client.get("/settings/sandbox-limits")

    assert response.status_code == 200
    body = response.text
    assert "No sandbox limits configured" in body
    assert "Nothing is capped" in body
    assert "No active grants" in body
    assert "No sandbox usage recorded this month" in body
    assert "About unattributed usage" in body
    assert "onclick=" not in body


@pytest.mark.asyncio
async def test_non_admin_cannot_reach_settings_page(member_client):
    response = await member_client.get("/settings/sandbox-limits")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_policy_via_form_assigns_and_renders(admin_client, limits_env):
    response = await admin_client.post(
        "/settings/sandbox-limits/create",
        data={
            "csrf_token": CSRF_TOKEN,
            "monthly_cpu_hours_limit": "12.5",
            "scope_mode": "global",
            "enforcement_mode": "warn",
            "warn_percent": "70",
            "month_timezone": "America/New_York",
            "assign_principal": "org",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    page = await admin_client.get("/settings/sandbox-limits")
    body = page.text
    assert "12.5 CPU-hours / month" in body
    assert "Shared organization pool" in body
    assert "Warn — allow, log at the threshold" in body
    assert "America/New_York" in body
    assert "1 policy" in body


@pytest.mark.asyncio
async def test_grant_requires_a_reason(admin_client):
    response = await admin_client.post(
        "/settings/sandbox-limits/grants",
        data={
            "csrf_token": CSRF_TOKEN,
            "cpu_hours": "5",
            "expires_at": (datetime.now(UTC) + timedelta(days=2)).strftime(
                "%Y-%m-%dT%H:%M"
            ),
            "reason": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "A grant needs a reason" in response.text


@pytest.mark.asyncio
async def test_page_markup_wraps_at_phone_width(admin_client, limits_env, db_pool):
    """Static responsiveness guarantees: wrapping grids and scrolled tables.

    A live phone-width render is recorded as evidence in the task report; this
    asserts the structural CSS that makes it hold.
    """
    await _org_policy(db_pool, limits_env["org"])
    response = await admin_client.get("/settings/sandbox-limits")
    body = response.text

    assert "flex-wrap" in body
    assert "overflow-x-auto" in body
    assert "min-w-0" in body
    assert "sm:grid-cols-3" in body
    assert "md:grid-cols-3" in body
    assert "break-words" in body


# ---------------------------------------------------------------------------
# Quota API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_quota_returns_effective_numbers(api_client, limits_env, db_pool):
    org = limits_env["org"]
    member = limits_env["member"]
    await _org_policy(db_pool, org, limit=10.0, warn=80)
    await SandboxQuotaRepository(db_pool).create_grant(
        str(org["id"]),
        cpu_hours=2.0,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        reason="headroom",
    )
    await _record_usage(db_pool, org, user_id=member["id"], cpu_hours=2.0)

    response = await api_client.get(
        "/api/sandboxes/quota", headers=_bearer(member)
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["used_cpu_hours"] == 2.0
    assert payload["limit_cpu_hours"] == 12.0  # 10 policy + 2 grant
    assert payload["remaining_cpu_hours"] == 10.0
    assert payload["percent"] == pytest.approx(16.667, abs=0.001)
    assert payload["mode"] == "block_new"
    assert payload["scope"] == "global"
    assert payload["warn"] is False
    assert payload["resets_at"].endswith("Z")


@pytest.mark.asyncio
async def test_api_quota_is_scoped_to_the_callers_usage_and_org(
    api_client, limits_env, db_pool
):
    org = limits_env["org"]
    member = limits_env["member"]
    other = limits_env["other"]
    repo = SandboxQuotaRepository(db_pool)

    policy = await repo.create_policy(
        str(org["id"]),
        monthly_cpu_hours_limit=5.0,
        scope_mode=SCOPE_INDIVIDUAL,
        enforcement_mode=ENFORCEMENT_BLOCK_NEW,
        month_timezone="UTC",
    )
    await repo.assign(
        policy["id"],
        organization_id=str(org["id"]),
        principal_type="user",
        principal_id=str(member["id"]),
    )
    await _record_usage(db_pool, org, user_id=member["id"], cpu_hours=1.0)
    await _record_usage(db_pool, org, user_id=other["id"], cpu_hours=4.0)

    member_payload = (
        await api_client.get("/api/sandboxes/quota", headers=_bearer(member))
    ).json()
    assert member_payload["mode"] == "block_new"
    assert member_payload["scope"] == "individual"
    assert member_payload["used_cpu_hours"] == 1.0
    assert member_payload["limit_cpu_hours"] == 5.0
    assert member_payload["remaining_cpu_hours"] == 4.0

    # A member who is not assigned the per-person policy has no applicable cap,
    # but still sees the organization's real consumption rather than a zero.
    other_payload = (
        await api_client.get("/api/sandboxes/quota", headers=_bearer(other))
    ).json()
    assert other_payload["scope"] == "none"
    assert other_payload["limit_cpu_hours"] is None
    assert other_payload["remaining_cpu_hours"] is None
    assert other_payload["used_cpu_hours"] == 5.0  # 1 + 4 org-wide


@pytest.mark.asyncio
async def test_api_quota_is_uncapped_without_policies(api_client, limits_env):
    response = await api_client.get(
        "/api/sandboxes/quota", headers=_bearer(limits_env["member"])
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["used_cpu_hours"] == 0.0
    assert payload["limit_cpu_hours"] is None
    assert payload["remaining_cpu_hours"] is None
    assert payload["percent"] is None
    assert payload["mode"] == "off"
    assert payload["scope"] == "none"
    assert payload["warn"] is False
    assert payload["resets_at"] is not None
