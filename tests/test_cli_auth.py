"""Tests for first-party CLI authentication (REST side).

Two layers:

* **Part A — the auth surface.** A ``cli``-scoped API key must be able to
  drive the client-facing data plane (chat, memories, …) and must be refused
  on the operator surfaces (secrets, users, organizations, …). Browser
  sessions must keep working unchanged.
* **Part B — the authorization endpoints.** RFC 8628 device flow, PKCE, and
  the key-minting behaviour of ``/api/auth/cli/*``.

The security tests here are the point of the feature: a CLI token's scopes
must not be a decoration.
"""

import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.api.deps import (
    CLI_ALLOWED_ROUTES,
    CurrentUser,
    _enforce_cli_allowlist,
)
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    create_session,
)
from lucent.db import ApiKeyRepository, get_pool
from lucent.rate_limit import reset_login_limiter

# ============================================================================
# Part A: API-key-or-session authentication and the CLI allowlist
# ============================================================================


class _FakeRequest:
    def __init__(self, method: str, path: str):
        self.method = method
        self.url = type("URL", (), {"path": path})()


def _cli_user(*, org_id=None, user_id=None) -> CurrentUser:
    return CurrentUser(
        id=user_id or uuid4(),
        organization_id=org_id or uuid4(),
        role="member",
        email=None,
        display_name=None,
        auth_method="api_key",
        api_key_scopes=["cli"],
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/chat/sessions"),
        ("POST", "/api/chat/stream-v2"),
        ("GET", "/api/memories/abc"),
        ("POST", "/api/memories"),
        ("POST", "/api/search"),
        ("POST", "/api/search/full"),
        ("GET", "/api/requests"),
        ("GET", "/api/requests/tasks/abc/events"),
        ("POST", "/api/reviews"),
        ("GET", "/api/handoffs"),
        ("GET", "/api/files/abc/content"),
        ("GET", "/api/definitions/agents"),
        ("POST", "/api/definitions/agents/abc/approve"),
        ("POST", "/api/definitions/agents/abc/reject"),
        ("POST", "/api/definitions/skills/abc/approve"),
        ("POST", "/api/definitions/skills/abc/reject"),
        ("POST", "/api/definitions/hooks/abc/approve"),
        ("POST", "/api/definitions/hooks/abc/reject"),
        ("GET", "/api/definitions/proposals"),
        ("GET", "/api/workflows/summary"),
        ("POST", "/api/workflows/abc/trigger"),
        ("GET", "/api/schedules"),
        ("PUT", "/api/schedules/abc"),
        ("DELETE", "/api/schedules/abc"),
        ("POST", "/api/schedules/abc/toggle"),
        ("POST", "/api/schedules/abc/trigger"),
        ("GET", "/api/schedules/abc/runs"),
        ("GET", "/api/remotes"),
        ("POST", "/api/remotes"),
        ("PATCH", "/api/remotes/abc"),
        ("POST", "/api/remotes/abc/rotate-token"),
        ("POST", "/api/remotes/abc/requeue-tasks"),
        ("GET", "/api/usage/tokens"),
        ("GET", "/api/auth/verify"),
        ("POST", "/api/auth/cli/revoke"),
        ("GET", "/api/users/me"),
        # Projects: list/detail/create/update plus sub-resource membership.
        ("GET", "/api/projects"),
        ("GET", "/api/projects/abc"),
        ("POST", "/api/projects"),
        ("PATCH", "/api/projects/abc"),
        ("GET", "/api/projects/abc/sessions"),
        ("POST", "/api/projects/abc/sessions"),
        ("DELETE", "/api/projects/abc/sessions"),
        ("GET", "/api/projects/abc/files"),
        ("POST", "/api/projects/abc/files"),
        ("DELETE", "/api/projects/abc/files"),
        ("GET", "/api/projects/abc/memories"),
        ("POST", "/api/projects/abc/memories"),
        ("DELETE", "/api/projects/abc/memories"),
        ("GET", "/api/projects/abc/interactions"),
        ("POST", "/api/projects/abc/interactions"),
        ("DELETE", "/api/projects/abc/interactions"),
    ],
)
def test_cli_allowlist_permits_client_surface(method, path):
    _enforce_cli_allowlist(_FakeRequest(method, path), _cli_user())


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/secrets"),
        ("POST", "/api/secrets"),
        ("GET", "/api/users"),
        # Only the exact `/me` path is admitted; the operator surface is not.
        ("GET", "/api/users/someone-else"),
        ("GET", "/api/groups"),
        ("GET", "/api/organizations"),
        ("GET", "/api/organizations/instance/users/by-email"),
        ("GET", "/api/audit"),
        ("GET", "/api/admin/models"),
        ("POST", "/api/definitions/mcp-servers/x/approve"),
        ("POST", "/api/definitions/tools/x/approve"),
        # Approval is admitted only for agents/skills/hooks; other definition
        # mutations stay off the client surface.
        ("POST", "/api/definitions/agents"),
        ("PATCH", "/api/definitions/agents/x"),
        ("DELETE", "/api/definitions/agents/x"),
        ("POST", "/api/sandboxes/templates/x/approve"),
        ("POST", "/api/requests/instances/register"),
        ("POST", "/api/remotes/x/claim"),
        ("POST", "/api/remotes/x/heartbeat"),
        ("POST", "/api/workflows/x/webhook"),
        # Project deletion is destructive org-level state and stays closed.
        ("DELETE", "/api/projects/abc"),
        ("GET", "/api/daemon/tasks"),
    ],
)
def test_cli_allowlist_denies_operator_surface(method, path):
    with pytest.raises(Exception) as excinfo:
        _enforce_cli_allowlist(_FakeRequest(method, path), _cli_user())
    assert getattr(excinfo.value, "status_code", None) == 403
    assert "cli" in str(getattr(excinfo.value, "detail", ""))


@pytest_asyncio.fixture
async def cli_client():
    """An httpx client bound to the real app (no dependency overrides)."""
    app = create_app()
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest_asyncio.fixture
async def cli_key(db_pool, test_user):
    """Mint a real ``cli``-scoped key for the test user."""
    repo = ApiKeyRepository(db_pool)
    record, plain_key = await repo.create(
        user_id=test_user["id"],
        organization_id=test_user["organization_id"],
        name=f"cli:{uuid4().hex[:8]}",
        scopes=["cli"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
    )
    return record, plain_key


def _bearer(plain_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain_key}"}


@pytest.mark.asyncio
async def test_cli_key_reaches_chat(cli_client, cli_key, test_user):
    _record, plain_key = cli_key
    response = await cli_client.get("/api/chat/sessions", headers=_bearer(plain_key))
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_cli_key_reaches_memories(cli_client, cli_key, test_memory):
    _record, plain_key = cli_key
    response = await cli_client.get(
        f"/api/memories/{test_memory['id']}", headers=_bearer(plain_key)
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_cli_key_rejected_on_secrets(cli_client, cli_key):
    _record, plain_key = cli_key
    response = await cli_client.get("/api/secrets", headers=_bearer(plain_key))
    assert response.status_code == 403, response.text
    assert "cli" in response.text


@pytest.mark.asyncio
async def test_cli_key_rejected_on_users(cli_client, cli_key):
    _record, plain_key = cli_key
    response = await cli_client.get("/api/users", headers=_bearer(plain_key))
    assert response.status_code == 403, response.text
    assert "cli" in response.text


@pytest.mark.asyncio
async def test_browser_session_still_reaches_chat(cli_client, test_user):
    token = await create_session(await get_pool(), test_user["id"])
    cli_client.cookies.set("lucent_session", token)
    response = await cli_client.get("/api/chat/sessions")
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_unauthenticated_is_rejected(cli_client):
    response = await cli_client.get("/api/chat/sessions")
    assert response.status_code == 401


def test_cli_allowlist_shape_is_nonempty():
    assert CLI_ALLOWED_ROUTES


# ============================================================================
# Part B: authorization endpoints (device flow + PKCE)
# ============================================================================

DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"


def _device_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


async def _start_device(cli_client, application="lucent-cli", device="tester-host"):
    response = await cli_client.post(
        "/api/auth/cli/device",
        json={"application_name": application, "device_name": device},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _poll(cli_client, device_code: str):
    return await cli_client.post(
        "/api/auth/cli/token",
        json={"device_code": device_code, "grant_type": DEVICE_GRANT_TYPE},
    )


async def _set_session(cli_client, test_user) -> None:
    token = await create_session(await get_pool(), test_user["id"])
    cli_client.cookies.set("lucent_session", token)


async def _decide(cli_client, test_user, user_code: str, decision: str):
    await _set_session(cli_client, test_user)
    page = await cli_client.get("/api/auth/cli/device", params={"user_code": user_code})
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, page.text
    csrf = match.group(1)
    cli_client.cookies.set(CSRF_COOKIE_NAME, csrf)
    response = await cli_client.post(
        "/api/auth/cli/device/decision",
        data={
            "user_code": user_code,
            CSRF_FIELD_NAME: csrf,
            "decision": decision,
        },
    )
    assert response.status_code == 200, response.text
    return page, response


@pytest.mark.asyncio
async def test_device_flow_happy_path(cli_client, test_user, test_organization, db_pool):
    data = await _start_device(cli_client)
    assert data["expires_in"] == 600
    assert data["interval"] == 5
    assert data["verification_uri"].endswith("/api/auth/cli/device")
    device_code = data["device_code"]
    user_code = data["user_code"]
    assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}", user_code)

    # Polling faster than `interval` is slow_down, not a redeem attempt.
    first = await _poll(cli_client, device_code)
    assert first.status_code == 400, first.text
    assert first.json()["error"] == "slow_down"

    # Wait out the interval; still unapproved → authorization_pending, never a key.
    await db_pool.execute(
        "UPDATE cli_device_codes SET last_polled_at = NOW() - INTERVAL '1 minute' "
        "WHERE device_code_hash = $1",
        _device_hash(device_code),
    )
    pending = await _poll(cli_client, device_code)
    assert pending.status_code == 400, pending.text
    assert pending.json()["error"] == "authorization_pending"
    assert "access_token" not in pending.json()

    # The human sees app + device + workspace and explicitly approves.
    page, _decision = await _decide(cli_client, test_user, user_code, "approve")
    assert "lucent-cli" in page.text
    assert "tester-host" in page.text
    assert test_organization["name"] in page.text

    token_response = await _poll(cli_client, device_code)
    assert token_response.status_code == 200, token_response.text
    payload = token_response.json()
    assert payload["access_token"].startswith("hs_")
    assert payload["scopes"] == ["cli"]
    assert payload["token_type"] == "Bearer"

    chat = await cli_client.get(
        "/api/chat/sessions",
        headers={"Authorization": f"Bearer {payload['access_token']}"},
    )
    assert chat.status_code == 200, chat.text

    # The device code is single-use: a replay never mints a second key.
    replay = await _poll(cli_client, device_code)
    assert replay.status_code == 400, replay.text
    assert replay.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_device_code_cannot_redeem_without_approval(cli_client, db_pool):
    data = await _start_device(cli_client)
    await db_pool.execute(
        "UPDATE cli_device_codes SET last_polled_at = NOW() - INTERVAL '1 minute' "
        "WHERE device_code_hash = $1",
        _device_hash(data["device_code"]),
    )
    for _ in range(3):
        await db_pool.execute(
            "UPDATE cli_device_codes SET last_polled_at = NOW() - INTERVAL '1 minute' "
            "WHERE device_code_hash = $1",
            _device_hash(data["device_code"]),
        )
        response = await _poll(cli_client, data["device_code"])
        assert response.status_code == 400
        assert response.json()["error"] == "authorization_pending"
        assert "access_token" not in response.json()


@pytest.mark.asyncio
async def test_device_denied_returns_access_denied(cli_client, test_user):
    data = await _start_device(cli_client)
    page, result = await _decide(cli_client, test_user, data["user_code"], "deny")
    assert "denied" in result.text.lower()
    response = await _poll(cli_client, data["device_code"])
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "access_denied"


@pytest.mark.asyncio
async def test_device_code_expiry_is_enforced(cli_client, db_pool):
    data = await _start_device(cli_client)
    await db_pool.execute(
        "UPDATE cli_device_codes SET expires_at = NOW() - INTERVAL '1 minute' "
        "WHERE device_code_hash = $1",
        _device_hash(data["device_code"]),
    )
    response = await _poll(cli_client, data["device_code"])
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "expired_token"


@pytest.mark.asyncio
async def test_device_token_is_single_use_under_concurrency(cli_client, test_user):
    import asyncio

    data = await _start_device(cli_client)
    await _decide(cli_client, test_user, data["user_code"], "approve")

    results = await asyncio.gather(
        _poll(cli_client, data["device_code"]),
        _poll(cli_client, data["device_code"]),
    )
    successes = [r for r in results if r.status_code == 200]
    failures = [r for r in results if r.status_code == 400]
    assert len(successes) == 1, [r.text for r in results]
    assert len(failures) == 1, [r.text for r in results]
    assert failures[0].json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_pkce_flow_happy_path(cli_client, test_user):
    await _set_session(cli_client, test_user)
    verifier, challenge = _pkce_pair()
    response = await cli_client.get(
        "/api/auth/cli/pkce/authorize",
        params={
            "redirect_uri": "http://127.0.0.1:8765/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "application_name": "lucent-cli",
            "device_name": "tester-host",
            "state": "state-123",
        },
    )
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith("http://127.0.0.1:8765/callback?")
    query = parse_qs(urlsplit(location).query)
    assert query["state"] == ["state-123"]
    code = query["code"][0]

    exchange = await cli_client.post(
        "/api/auth/cli/pkce/exchange",
        json={"code": code, "code_verifier": verifier},
    )
    assert exchange.status_code == 200, exchange.text
    token = exchange.json()["access_token"]
    assert token.startswith("hs_")
    assert exchange.json()["scopes"] == ["cli"]

    chat = await cli_client.get(
        "/api/chat/sessions", headers={"Authorization": f"Bearer {token}"}
    )
    assert chat.status_code == 200, chat.text

    replay = await cli_client.post(
        "/api/auth/cli/pkce/exchange",
        json={"code": code, "code_verifier": verifier},
    )
    assert replay.status_code == 400, replay.text
    assert replay.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_pkce_wrong_verifier_fails_and_does_not_consume(cli_client, test_user):
    await _set_session(cli_client, test_user)
    verifier, challenge = _pkce_pair()
    response = await cli_client.get(
        "/api/auth/cli/pkce/authorize",
        params={
            "redirect_uri": "http://127.0.0.1:8765/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]

    wrong = secrets.token_urlsafe(48)
    failed = await cli_client.post(
        "/api/auth/cli/pkce/exchange",
        json={"code": code, "code_verifier": wrong},
    )
    assert failed.status_code == 400, failed.text
    assert failed.json()["error"] == "invalid_grant"
    assert "access_token" not in failed.json()

    # A verification failure must not burn the user's code.
    succeeded = await cli_client.post(
        "/api/auth/cli/pkce/exchange",
        json={"code": code, "code_verifier": verifier},
    )
    assert succeeded.status_code == 200, succeeded.text


@pytest.mark.asyncio
async def test_pkce_plain_challenge_method_is_rejected(cli_client, db_pool):
    response = await cli_client.get(
        "/api/auth/cli/pkce/authorize",
        params={
            "redirect_uri": "http://127.0.0.1:8765/callback",
            "code_challenge": "irrelevant",
            "code_challenge_method": "plain",
        },
    )
    assert response.status_code == 400, response.text
    assert "plain" in response.text.lower()
    assert "location" not in response.headers


@pytest.mark.asyncio
async def test_pkce_non_loopback_redirect_is_rejected_without_redirect(cli_client, db_pool):
    _verifier, challenge = _pkce_pair()
    response = await cli_client.get(
        "/api/auth/cli/pkce/authorize",
        params={
            "redirect_uri": "https://evil.example.com/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 400, response.text
    assert "loopback" in response.text.lower()
    assert "location" not in response.headers


@pytest.mark.asyncio
async def test_pkce_expiry_is_enforced(cli_client, test_user, db_pool):
    await _set_session(cli_client, test_user)
    verifier, challenge = _pkce_pair()
    response = await cli_client.get(
        "/api/auth/cli/pkce/authorize",
        params={
            "redirect_uri": "http://127.0.0.1:8765/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
    await db_pool.execute(
        "UPDATE cli_pkce_codes SET expires_at = NOW() - INTERVAL '1 minute' "
        "WHERE code_hash = $1",
        hashlib.sha256(code.encode()).hexdigest(),
    )
    exchange = await cli_client.post(
        "/api/auth/cli/pkce/exchange",
        json={"code": code, "code_verifier": verifier},
    )
    assert exchange.status_code == 400, exchange.text
    assert exchange.json()["error"] == "expired_token"


def _user_code_hash(user_code: str) -> str:
    normalized = "".join(ch for ch in user_code.upper() if ch.isalnum())
    return hashlib.sha256(normalized.encode()).hexdigest()


@pytest.mark.asyncio
async def test_device_page_requires_a_session(cli_client, db_pool):
    response = await cli_client.get(
        "/api/auth/cli/device",
        params={"user_code": "ABCD-EFGH"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    # The approval page must be preserved in `next`; a bare /login would send
    # the user to chat after signing in and silently skip the Approve/Deny step.
    assert response.headers["location"] == (
        "/login?next=%2Fapi%2Fauth%2Fcli%2Fdevice%3Fuser_code%3DABCD-EFGH"
    )


# ============================================================================
# Login redirect: the `next` hand-off into the CLI approval page
# ============================================================================


class _AcceptingProvider:
    """Stand-in auth provider: any credentials resolve to the test user."""

    def __init__(self, user):
        self._user = user

    async def authenticate(self, credentials):  # noqa: ARG002 — accepted for shape
        return self._user

    def get_login_fields(self):
        return [
            {"name": "username", "label": "Username", "type": "text"},
            {"name": "password", "label": "Password", "type": "password"},
        ]


def _fake_provider_getter(user):
    async def _get_auth_provider():
        return _AcceptingProvider(user)

    return _get_auth_provider


async def _post_login(cli_client, next_value, *, user, csrf="csrf-token-for-test"):
    reset_login_limiter()
    cli_client.cookies.set(CSRF_COOKIE_NAME, csrf)
    data = {
        "username": "ignored",
        "password": "ignored",
        CSRF_FIELD_NAME: csrf,
    }
    if next_value is not None:
        data["next"] = next_value
    return await cli_client.post("/login", data=data, follow_redirects=False)


PKCE_NEXT = (
    "/api/auth/cli/pkce/authorize?code_challenge=abc"
    "&code_challenge_method=S256"
    "&redirect_uri=http%3A%2F%2F127.0.0.1%3A8766%2Fcb&state=xyz&client_name=test"
)


@pytest.mark.asyncio
async def test_login_next_with_query_string_redirects_to_approval(
    cli_client, test_user, monkeypatch
):
    """A successful login honours `next`, query string and all."""
    monkeypatch.setattr(
        "lucent.web.routes.auth.get_auth_provider",
        _fake_provider_getter(test_user),
    )
    response = await _post_login(cli_client, PKCE_NEXT, user=test_user)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == PKCE_NEXT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evil_next",
    [
        "https://evil.example/steal",
        "//evil.example/steal",
        "/\\evil.example/steal",
        "http://127.0.0.1:8766@evil.example/",
    ],
)
async def test_login_rejects_open_redirect_next(
    cli_client, test_user, monkeypatch, evil_next
):
    """Absolute and protocol-relative `next` values fall back to "/"."""
    monkeypatch.setattr(
        "lucent.web.routes.auth.get_auth_provider",
        _fake_provider_getter(test_user),
    )
    response = await _post_login(cli_client, evil_next, user=test_user)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
async def test_login_page_embeds_next_in_form(cli_client, db_pool):
    """The GET form must carry `next` so the POST handler can see it."""
    response = await cli_client.get(
        "/login",
        params={"next": "/api/auth/cli/device?user_code=ABCD-EFGH"},
        follow_redirects=False,
    )
    assert response.status_code == 200, response.text
    assert 'name="next" value="/api/auth/cli/device?user_code=ABCD-EFGH"' in response.text


@pytest.mark.asyncio
async def test_device_decision_without_session_redirects_back_to_approval(
    cli_client, db_pool
):
    """A POST that outlived its session returns to the approval page, not chat."""
    response = await cli_client.post(
        "/api/auth/cli/device/decision",
        data={"user_code": "ABCD-EFGH", "decision": "approve"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == (
        "/login?next=%2Fapi%2Fauth%2Fcli%2Fdevice%3Fuser_code%3DABCD-EFGH"
    )


@pytest.mark.asyncio
async def test_device_decision_requires_csrf(cli_client, test_user, db_pool):
    data = await _start_device(cli_client)
    await _set_session(cli_client, test_user)
    # Session present, but no CSRF cookie/form pair: the approval must not happen.
    response = await cli_client.post(
        "/api/auth/cli/device/decision",
        data={"user_code": data["user_code"], "decision": "approve"},
    )
    assert response.status_code == 403, response.text
    status = await db_pool.fetchval(
        "SELECT status FROM cli_device_codes WHERE user_code_hash = $1",
        _user_code_hash(data["user_code"]),
    )
    assert status == "pending"
