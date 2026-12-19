"""Boundary tests for the ``cli``-scoped API key.

These are the security tests for the first-party CLI credential. A ``cli``
key drives the client data plane and *only* that:

* it must be refused by ``/mcp`` (the MCP denylist in ``db/api_key.py``), while
  an ordinary read+write key is still accepted there — the chat agent
  authenticates to MCP exactly that way;
* it reaches the project, remote-management, schedule, chat-status, and
  ``/api/users/me`` surfaces it needs;
* it remains refused on operator surfaces (secrets/users/organizations) and on
  the remote-agent protocol endpoints (claim/heartbeat);
* it can revoke itself, and only itself: a non-``cli`` key gets 403.

Every test runs against the disposable test database (port 5434) provided by
``tests/conftest.py``.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.db import ApiKeyRepository, UserRepository


def _bearer(plain_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain_key}"}


async def _mint_key(pool, user, scopes, *, prefix="cli"):
    repo = ApiKeyRepository(pool)
    record, plain_key = await repo.create(
        user_id=user["id"],
        organization_id=user["organization_id"],
        name=f"{prefix}:{uuid4().hex[:8]}",
        scopes=scopes,
        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
    )
    return record, plain_key


@pytest_asyncio.fixture
async def raw_client():
    app = create_app()
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def cli_key(db_pool, test_user):
    return await _mint_key(db_pool, test_user, ["cli"])


@pytest_asyncio.fixture
async def default_key(db_pool, test_user):
    return await _mint_key(db_pool, test_user, ["read", "write"], prefix="default")


@pytest_asyncio.fixture
async def owner_user(db_pool, test_organization, clean_test_data):
    """An owner: remote registration is an owner-level trust decision."""
    user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}owner",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}owner@test.com",
        display_name=f"{clean_test_data}Owner",
        role="owner",
    )
    return user


@pytest_asyncio.fixture
async def owner_cli_key(db_pool, owner_user):
    return await _mint_key(db_pool, owner_user, ["cli"])


# ── /mcp: the second door ─────────────────────────────────────────────────


async def _call_mcp(plain_key: str):
    """Drive the real ``MCPAuthMiddleware`` with a recording inner app.

    Returns ``(inner_called, status, body_bytes)``.
    """
    from lucent.server import MCPAuthMiddleware

    calls: list[dict] = []

    async def inner(scope, receive, send):
        calls.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = MCPAuthMiddleware(inner)
    messages: list[dict] = []

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "path": "/mcp",
        "headers": [(b"authorization", f"Bearer {plain_key}".encode())],
    }
    await middleware(scope, AsyncMock(), send)

    status = next(
        (m["status"] for m in messages if m["type"] == "http.response.start"), None
    )
    body = b"".join(
        m.get("body", b"")
        for m in messages
        if m["type"] == "http.response.body"
    )
    return bool(calls), status, body


@pytest.mark.asyncio
async def test_cli_key_is_rejected_on_mcp(db_pool, cli_key):
    """The REST allowlist must not be bypassable through /mcp.

    ``MCPAuthMiddleware`` denies on scope membership, so the failure is a
    JSON-RPC error body rather than FastAPI's ``detail`` shape.
    """
    _record, plain_key = cli_key
    inner_called, status, body = await _call_mcp(plain_key)

    assert inner_called is False
    assert status == 403, body
    payload = httpx.Response(status_code=status, content=body).json()
    assert payload["jsonrpc"] == "2.0"
    assert payload["error"]["code"] == -32001
    assert "REST-only" in payload["error"]["message"]
    assert "cli" in payload["error"]["message"]


@pytest.mark.asyncio
async def test_default_read_write_key_is_still_accepted_on_mcp(db_pool, default_key):
    """The chat agent path must keep working: default keys reach MCP."""
    _record, plain_key = default_key
    inner_called, status, body = await _call_mcp(plain_key)

    assert inner_called is True
    assert status == 200, body


# ── Admitted surfaces ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cli_key_reaches_projects(raw_client, cli_key):
    _record, plain_key = cli_key
    headers = _bearer(plain_key)

    created = await raw_client.post(
        "/api/projects", headers=headers, json={"name": "cli-project"}
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]

    listed = await raw_client.get("/api/projects", headers=headers)
    assert listed.status_code == 200, listed.text

    detail = await raw_client.get(f"/api/projects/{project_id}", headers=headers)
    assert detail.status_code == 200, detail.text

    updated = await raw_client.patch(
        f"/api/projects/{project_id}", headers=headers, json={"name": "renamed"}
    )
    assert updated.status_code == 200, updated.text

    # Sub-resource membership is admitted for all four child kinds.
    added = await raw_client.post(
        f"/api/projects/{project_id}/files",
        headers=headers,
        json={"file_ids": [str(uuid4())]},
    )
    assert added.status_code == 200, added.text

    for child in ("sessions", "memories", "interactions"):
        listed_child = await raw_client.get(
            f"/api/projects/{project_id}/{child}", headers=headers
        )
        assert listed_child.status_code == 200, listed_child.text

    # ...but deleting the project itself is still refused by the allowlist.
    deleted = await raw_client.delete(f"/api/projects/{project_id}", headers=headers)
    assert deleted.status_code == 403, deleted.text


@pytest.mark.asyncio
async def test_cli_key_reaches_remote_management(raw_client, owner_cli_key):
    """Registering a remote (which mints the one-time lr_ token) is admitted."""
    _record, plain_key = owner_cli_key
    response = await raw_client.post(
        "/api/remotes",
        headers=_bearer(plain_key),
        json={"name": f"cli-remote-{uuid4().hex[:8]}"},
    )
    assert response.status_code in (200, 201), response.text
    body = response.json()
    assert body.get("token") or body.get("plain_token") or body.get("api_key")


@pytest.mark.asyncio
async def test_cli_key_cannot_use_remote_agent_protocol(raw_client, owner_cli_key):
    """Claim/heartbeat belong to the remote-agent credential, not a human key."""
    _record, plain_key = owner_cli_key
    remote_id = uuid4()
    for path in (
        f"/api/remotes/{remote_id}/claim",
        f"/api/remotes/{remote_id}/heartbeat",
    ):
        response = await raw_client.post(path, headers=_bearer(plain_key), json={})
        assert response.status_code == 403, f"{path}: {response.text}"
        assert "cli" in response.text


@pytest.mark.asyncio
async def test_cli_key_reaches_schedule_update_and_delete(raw_client, cli_key):
    """The workflow add/toggle/delete commands ride the schedule routes."""
    _record, plain_key = cli_key
    headers = _bearer(plain_key)

    created = await raw_client.post(
        "/api/schedules",
        headers=headers,
        json={"title": "cli-schedule", "schedule_type": "manual"},
    )
    assert created.status_code in (200, 201), created.text
    schedule_id = created.json()["id"]

    live = True
    try:
        updated = await raw_client.put(
            f"/api/schedules/{schedule_id}", headers=headers, json={"title": "renamed"}
        )
        assert updated.status_code == 200, updated.text

        toggled = await raw_client.post(
            f"/api/schedules/{schedule_id}/toggle",
            headers=headers,
            json={"enabled": False},
        )
        assert toggled.status_code == 200, toggled.text

        runs = await raw_client.get(
            f"/api/schedules/{schedule_id}/runs", headers=headers
        )
        assert runs.status_code == 200, runs.text

        deleted = await raw_client.delete(
            f"/api/schedules/{schedule_id}", headers=headers
        )
        assert deleted.status_code in (200, 204), deleted.text
        live = False
    finally:
        # schedules.created_by references users without ON DELETE CASCADE, so a
        # leaked row breaks the shared fixture teardown. Remove it on failure.
        if live:
            await raw_client.delete(f"/api/schedules/{schedule_id}", headers=headers)


@pytest.mark.asyncio
async def test_cli_key_reaches_chat_status(raw_client, cli_key):
    """The cheap liveness probe must accept the bearer the rest of chat uses."""
    _record, plain_key = cli_key
    response = await raw_client.get("/api/chat/status", headers=_bearer(plain_key))
    assert response.status_code == 200, response.text
    assert response.json()["available"] is True


@pytest.mark.asyncio
async def test_cli_key_reaches_users_me(raw_client, cli_key, test_user):
    _record, plain_key = cli_key
    response = await raw_client.get("/api/users/me", headers=_bearer(plain_key))
    assert response.status_code == 200, response.text
    assert response.json()["email"] == test_user["email"]


# ── Sandboxes: reads admitted, compute denied ─────────────────────────────
#
# ``lucent-cli sandbox list``/``get`` need the template reads. Everything that
# could start, stop, or change compute stays outside the ``cli`` allowlist: a
# human CLI key must never be able to provision a sandbox.

_SANDBOX_ID = "00000000-0000-4000-8000-0000000000ff"
_SANDBOX_TEMPLATE_ID = "00000000-0000-4000-8000-0000000000fe"


@pytest.mark.asyncio
async def test_cli_key_reaches_sandbox_list_and_template_list(raw_client, cli_key):
    """Both read endpoints are admitted; the payload is the shared envelope."""
    _record, plain_key = cli_key
    headers = _bearer(plain_key)

    sandboxes = await raw_client.get("/api/sandboxes", headers=headers)
    assert sandboxes.status_code == 200, sandboxes.text
    assert isinstance(sandboxes.json().get("items"), list)

    templates = await raw_client.get("/api/sandboxes/templates", headers=headers)
    assert templates.status_code == 200, templates.text
    body = templates.json()
    assert isinstance(body.get("items"), list)
    assert "sandboxes_enabled" in body


@pytest.mark.asyncio
async def test_cli_key_template_detail_is_admitted_but_clearance_driven(
    raw_client, cli_key
):
    """An unknown id reaches the handler (404), not the allowlist (403).

    This is the precise proof that ``sandbox get <id>`` is admitted even when
    the caller has no template to look at: the refusal, if any, comes from the
    clearance-driven repository rather than from the CLI scope.
    """
    _record, plain_key = cli_key
    response = await raw_client.get(
        f"/api/sandboxes/templates/{_SANDBOX_TEMPLATE_ID}",
        headers=_bearer(plain_key),
    )
    assert response.status_code == 404, response.text
    assert "does not allow this endpoint" not in response.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        # Instance lifecycle — starting, stopping, and deleting compute.
        ("POST", "/api/sandboxes"),
        ("POST", f"/api/sandboxes/{_SANDBOX_ID}/exec"),
        ("POST", f"/api/sandboxes/{_SANDBOX_ID}/stop"),
        ("DELETE", f"/api/sandboxes/{_SANDBOX_ID}"),
        ("GET", "/api/sandboxes/quota"),
        # Template writes and the approval decisions.
        ("POST", "/api/sandboxes/templates"),
        ("PATCH", f"/api/sandboxes/templates/{_SANDBOX_TEMPLATE_ID}"),
        ("DELETE", f"/api/sandboxes/templates/{_SANDBOX_TEMPLATE_ID}"),
        ("POST", f"/api/sandboxes/templates/{_SANDBOX_TEMPLATE_ID}/approve"),
        ("POST", f"/api/sandboxes/templates/{_SANDBOX_TEMPLATE_ID}/reject"),
        ("POST", f"/api/sandboxes/templates/{_SANDBOX_TEMPLATE_ID}/launch"),
    ],
)
@pytest.mark.asyncio
async def test_cli_key_cannot_mutate_sandboxes(raw_client, cli_key, method, path):
    """Every sandbox mutation is refused by the allowlist, before any handler."""
    _record, plain_key = cli_key
    response = await raw_client.request(
        method, path, headers=_bearer(plain_key), json={}
    )
    assert response.status_code == 403, f"{method} {path}: {response.text}"
    assert "cli" in response.text


@pytest.mark.asyncio
async def test_cli_key_still_refused_on_admin_surfaces(raw_client, cli_key):
    """Admitting sandbox reads must not open any administrative read."""
    _record, plain_key = cli_key
    for path in ("/api/admin/models", "/api/admin/backends", "/api/admin/engines"):
        response = await raw_client.get(path, headers=_bearer(plain_key))
        assert response.status_code == 403, f"{path}: {response.text}"
        assert "cli" in response.text


# ── Still-refused surfaces ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    ["/api/secrets", "/api/users", "/api/organizations"],
)
@pytest.mark.asyncio
async def test_cli_key_still_rejected_on_operator_surfaces(raw_client, cli_key, path):
    _record, plain_key = cli_key
    response = await raw_client.get(path, headers=_bearer(plain_key))
    assert response.status_code == 403, response.text
    assert "cli" in response.text


# ── Self-revoke loop ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cli_key_can_revoke_itself(raw_client, cli_key):
    record, plain_key = cli_key
    headers = _bearer(plain_key)

    response = await raw_client.post("/api/auth/cli/revoke", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revoked"] is True
    assert body["status"] == "revoked"
    assert body["key_id"] == str(record["id"])
    # Never echo the credential or its hash back.
    assert plain_key not in response.text
    assert "key_hash" not in response.text

    # The revoked key is dead everywhere: the cheap verifier and a real route.
    verify = await raw_client.get("/api/auth/verify", headers=headers)
    assert verify.status_code == 401, verify.text
    protected = await raw_client.get("/api/chat/sessions", headers=headers)
    assert protected.status_code == 401, protected.text

    # Repeat logout: the key no longer authenticates, so this is a 401 before
    # the handler — clients treat it as "already logged out". Asserted here so
    # the documented contract cannot silently change.
    repeat = await raw_client.post("/api/auth/cli/revoke", headers=headers)
    assert repeat.status_code == 401, repeat.text


@pytest.mark.asyncio
async def test_revoke_refuses_non_cli_key(raw_client, default_key):
    """A general read+write key must not be self-revocable through this route."""
    _record, plain_key = default_key
    response = await raw_client.post(
        "/api/auth/cli/revoke", headers=_bearer(plain_key)
    )
    assert response.status_code == 403, response.text
    assert "cli" in response.text

    # ...and the key still works: the refusal did not revoke it.
    still_valid = await raw_client.get("/api/auth/verify", headers=_bearer(plain_key))
    assert still_valid.status_code == 200, still_valid.text
