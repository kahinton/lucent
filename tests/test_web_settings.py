"""Integration tests for settings web routes in web/routes.py.

Tests:
- GET  /settings                           (settings page)
- POST /settings/api-keys                  (create API key)
- POST /settings/api-keys/{key_id}/revoke  (revoke API key)
"""

import re
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent import settings as runtime_settings
from lucent.api.app import create_app
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    SESSION_COOKIE_NAME,
    create_session,
    set_user_password,
)
from lucent.db import (
    ApiKeyRepository,
    ModelRepository,
    OrganizationRepository,
    RuntimeSettingsRepository,
    UserRepository,
)
from lucent.db.groups import GroupRepository

TEST_PASSWORD = "TestPass1"


@pytest_asyncio.fixture
async def web_prefix(db_pool):
    test_id = str(uuid4())[:8]
    prefix = f"test_webset_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memory_audit_log WHERE memory_id IN "
            "(SELECT id FROM memories WHERE username LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM memory_access_log WHERE memory_id IN "
            "(SELECT id FROM memories WHERE username LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute("DELETE FROM memories WHERE username LIKE $1", f"{prefix}%")
        await conn.execute(
            "DELETE FROM api_keys WHERE user_id IN "
            "(SELECT id FROM users WHERE external_id LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM models WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM groups WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute("DELETE FROM users WHERE external_id LIKE $1", f"{prefix}%")
        await conn.execute("DELETE FROM organizations WHERE name LIKE $1", f"{prefix}%")


@pytest_asyncio.fixture
async def web_user(db_pool, web_prefix):
    org_repo = OrganizationRepository(db_pool)
    org = await org_repo.create(name=f"{web_prefix}org")
    user_repo = UserRepository(db_pool)
    user = await user_repo.create(
        external_id=f"{web_prefix}user",
        provider="basic",
        organization_id=org["id"],
        email=f"{web_prefix}user@test.com",
        display_name=f"{web_prefix}User",
    )
    await set_user_password(db_pool, user["id"], TEST_PASSWORD)
    token = await create_session(db_pool, user["id"])
    return user, org, token


@pytest_asyncio.fixture
async def client(db_pool, web_user):
    _user, _org, session_token = web_user
    csrf_token = "test-csrf-token-set123"
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: session_token, CSRF_COOKIE_NAME: csrf_token},
    ) as c:
        c._csrf_token = csrf_token
        yield c


def _csrf_data(client: httpx.AsyncClient, extra: dict | None = None) -> dict:
    data = {CSRF_FIELD_NAME: client._csrf_token}
    if extra:
        data.update(extra)
    return data


async def _promote_web_user(db_pool, web_user, role: str = "admin") -> None:
    user, _org, _token = web_user
    user_repo = UserRepository(db_pool)
    await user_repo.update_role(user["id"], role)


# ---------------------------------------------------------------------------
# GET /settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settings_page_returns_200(client):
    resp = await client.get("/settings", follow_redirects=True)
    assert resp.status_code == 200
    assert "Settings" in resp.text


@pytest.mark.asyncio
async def test_settings_unauthenticated_redirects(db_pool):
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/settings", follow_redirects=False)
        assert resp.status_code in (302, 303)
        assert resp.headers.get("location", "") == "/settings/account"


# ---------------------------------------------------------------------------
# POST /settings/api-keys
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_api_key(client):
    resp = await client.post(
        "/settings/api-keys",
        data=_csrf_data(client, {"name": "integration-test-key"}),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert "/settings" in location
    assert "new_key=" in location


@pytest.mark.asyncio
async def test_create_api_key_without_csrf_fails(client):
    resp = await client.post(
        "/settings/api-keys",
        data={"name": "no-csrf-key"},
        follow_redirects=False,
    )
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# POST /settings/api-keys/{key_id}/revoke
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoke_api_key(client, db_pool, web_user):
    user, org, _token = web_user
    api_key_repo = ApiKeyRepository(db_pool)
    key_record, _plain_key = await api_key_repo.create(
        user_id=user["id"],
        organization_id=org["id"],
        name="revoke-me",
    )

    resp = await client.post(
        f"/settings/api-keys/{key_record['id']}/revoke",
        data=_csrf_data(client),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "/settings" in resp.headers["location"]


@pytest.mark.asyncio
async def test_revoke_nonexistent_key_returns_404(client):
    fake_id = str(uuid4())
    resp = await client.post(
        f"/settings/api-keys/{fake_id}/revoke",
        data=_csrf_data(client),
        follow_redirects=False,
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# /settings/runtime
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_settings_page_requires_admin(client):
    resp = await client.get("/settings/runtime", follow_redirects=False)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_runtime_settings_page_shows_env_fallback(
    client,
    db_pool,
    web_user,
    monkeypatch,
):
    await _promote_web_user(db_pool, web_user)
    monkeypatch.setenv("LUCENT_SEARCH_VITALITY_BOOST_ALPHA", "0.2")
    runtime_settings.clear_runtime_setting_cache()

    resp = await client.get("/settings/runtime")

    assert resp.status_code == 200
    assert "Runtime Settings" in resp.text
    assert "From env" in resp.text
    assert "LUCENT_SEARCH_VITALITY_BOOST_ALPHA" in resp.text
    assert "Default model" in resp.text
    assert "Chat model" in resp.text
    assert "GitHub token" in resp.text
    assert "Locked" in resp.text
    assert 'data-runtime-toggle' in resp.text


def test_daemon_source_reload_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("LUCENT_DAEMON_SOURCE_RELOAD", raising=False)
    runtime_settings.clear_runtime_setting_cache()

    assert runtime_settings.daemon_source_reload_enabled() is False
    definition = runtime_settings.get_runtime_setting_definition(
        "daemon.source_reload_enabled"
    )
    assert definition is not None
    assert definition.requires_restart is True


def test_langchain_tool_round_limit_defaults_to_a_bound_and_accepts_env_override(
    monkeypatch,
):
    monkeypatch.delenv("LUCENT_LANGCHAIN_MAX_TOOL_ROUNDS", raising=False)
    runtime_settings.clear_runtime_setting_cache()

    # Default is a positive bound: 0 == unlimited was the runaway-loop defect.
    assert runtime_settings.langchain_max_tool_rounds() == 100

    monkeypatch.setenv("LUCENT_LANGCHAIN_MAX_TOOL_ROUNDS", "250")
    assert runtime_settings.langchain_max_tool_rounds() == 250
    definition = runtime_settings.get_runtime_setting_definition("langchain.max_tool_rounds")
    assert definition is not None
    assert definition.min_value == 0
    assert definition.max_value == 1000


@pytest.mark.asyncio
async def test_runtime_setting_update_persists_db_value(
    client,
    db_pool,
    web_user,
    monkeypatch,
):
    user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    monkeypatch.setenv("LUCENT_SEARCH_VITALITY_BOOST_ALPHA", "0.2")
    runtime_settings.clear_runtime_setting_cache()

    resp = await client.post(
        "/settings/runtime/memory.search_vitality_boost_alpha",
        data=_csrf_data(client, {"value": "0.27"}),
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/settings/runtime?success=")

    repo = RuntimeSettingsRepository(db_pool)
    row = await repo.get_setting(org["id"], "memory.search_vitality_boost_alpha")
    assert row is not None
    assert row["value"] == 0.27
    assert row["updated_by"] == user["id"]
    assert runtime_settings.search_vitality_boost_alpha(
        organization_id=org["id"],
    ) == 0.27


@pytest.mark.asyncio
async def test_runtime_setting_disables_org_sandboxes_and_custom_tooling(
    client,
    db_pool,
    web_user,
):
    user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    runtime_settings.clear_runtime_setting_cache()
    assert runtime_settings.sandboxes_enabled(organization_id=org["id"]) is True

    resp = await client.post(
        "/settings/runtime/features.sandboxes_enabled",
        data=_csrf_data(client, {"value": "false"}),
        follow_redirects=False,
    )

    assert resp.status_code == 303
    repo = RuntimeSettingsRepository(db_pool)
    row = await repo.get_setting(org["id"], "features.sandboxes_enabled")
    assert row is not None
    assert row["value"] is False
    assert row["updated_by"] == user["id"]
    assert runtime_settings.sandboxes_enabled(organization_id=org["id"]) is False
    assert runtime_settings.custom_tooling_enabled(organization_id=org["id"]) is False
    runtime_settings.clear_runtime_setting_cache(str(org["id"]))


@pytest.mark.asyncio
async def test_runtime_default_model_drives_model_registry(
    client,
    db_pool,
    web_user,
):
    from lucent.auth import set_current_user
    from lucent.model_registry import ModelInfo, get_default_model_id

    user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    runtime_settings.clear_runtime_setting_cache()
    model_id = f"test-default-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test",
        "DB Default",
        org_id=str(org["id"]),
    )

    resp = await client.post(
        "/settings/runtime/models.default_model",
        data=_csrf_data(client, {"value": model_id}),
        follow_redirects=False,
    )

    assert resp.status_code == 303
    set_current_user({"id": user["id"], "organization_id": org["id"]})
    try:
        selected = get_default_model_id(
            models=[
                ModelInfo(
                    id="fallback-model",
                    provider="test",
                    name="Fallback",
                    category="general",
                ),
                ModelInfo(
                    id=model_id,
                    provider="test",
                    name="DB Default",
                    category="general",
                ),
            ]
        )
    finally:
        set_current_user(None)
    assert selected == model_id


@pytest.mark.asyncio
async def test_runtime_setting_reset_uses_env_fallback(
    client,
    db_pool,
    web_user,
    monkeypatch,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    monkeypatch.setenv("LUCENT_SEARCH_VITALITY_BOOST_ALPHA", "0.31")
    runtime_settings.clear_runtime_setting_cache()

    await client.post(
        "/settings/runtime/memory.search_vitality_boost_alpha",
        data=_csrf_data(client, {"value": "0.27"}),
        follow_redirects=False,
    )
    assert runtime_settings.search_vitality_boost_alpha(
        organization_id=org["id"],
    ) == 0.27

    resp = await client.post(
        "/settings/runtime/memory.search_vitality_boost_alpha/reset",
        data=_csrf_data(client),
        follow_redirects=False,
    )

    assert resp.status_code == 303
    repo = RuntimeSettingsRepository(db_pool)
    row = await repo.get_setting(org["id"], "memory.search_vitality_boost_alpha")
    assert row is None
    assert runtime_settings.search_vitality_boost_alpha(
        organization_id=org["id"],
    ) == 0.31


@pytest.mark.asyncio
async def test_runtime_setting_update_json_response(
    client,
    db_pool,
    web_user,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    runtime_settings.clear_runtime_setting_cache()
    model_id = f"gpt-4.1-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test",
        "GPT 4.1",
        org_id=str(org["id"]),
    )

    resp = await client.post(
        "/settings/runtime/models.chat_model",
        data=_csrf_data(client, {"value": model_id}),
        headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        follow_redirects=False,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["message"] == "Chat model updated."
    assert payload["setting"]["key"] == "models.chat_model"
    assert payload["setting"]["source"] == "database"
    assert payload["setting"]["source_label"] == "Saved in DB"
    assert payload["setting"]["display_value"] == model_id
    assert runtime_settings.chat_model_id(organization_id=org["id"]) == model_id


@pytest.mark.asyncio
async def test_runtime_model_setting_renders_typed_selector(
    client,
    db_pool,
    web_user,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    model_id = f"typed-selector-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test-provider",
        "Typed Selector",
        org_id=str(org["id"]),
    )

    resp = await client.get("/settings/runtime")

    assert resp.status_code == 200
    assert f'<option value="{model_id}"' in resp.text
    assert "Typed Selector — test-provider" in resp.text


@pytest.mark.asyncio
async def test_runtime_model_setting_rejects_unknown_model(
    client,
    db_pool,
    web_user,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)

    resp = await client.post(
        "/settings/runtime/models.chat_model",
        data=_csrf_data(client, {"value": "not-a-registered-model"}),
        headers={"Accept": "application/json", "X-Requested-With": "fetch"},
    )

    assert resp.status_code == 400
    assert "Select an available value" in resp.json()["error"]
    assert await RuntimeSettingsRepository(db_pool).get_setting(
        org["id"], "models.chat_model"
    ) is None


@pytest.mark.asyncio
async def test_models_edit_no_longer_sets_ownership(
    client, db_pool, web_user
):
    """Models belong to the organization (131): the Edit form no longer
    carries an 'Available to' selector, and submitted owner_scope values are
    ignored — access only comes from grants in the Manage access modal."""
    user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    local_user = await UserRepository(db_pool).create(
        external_id=f"model-user-{org['id']}",
        provider="local",
        organization_id=org["id"],
        email="model-user@example.com",
        display_name="Model User",
        role="member",
    )
    model_id = f"group-model-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test-provider",
        "Group Model",
        org_id=str(org["id"]),
    )

    response = await client.post(
        f"/settings/models/{model_id}/edit",
        data=_csrf_data(
            client,
            {
                "name": "Group Model",
                "provider": "test-provider",
                "category": "general",
                "api_model_id": model_id,
                "context_window": "0",
                "owner_scope": f"user:{local_user['id']}",
                "supports_tools": "true",
            },
        ),
        follow_redirects=False,
    )

    assert response.status_code == 303
    model = await ModelRepository(db_pool).get_model(model_id)
    assert model["owner_user_id"] is None
    assert model["owner_group_id"] is None

    page = await client.get("/settings/models")
    assert page.status_code == 200
    assert "Configure model availability and who can use each model." in page.text
    assert 'name="owner_scope"' not in page.text
    assert "Available to" not in page.text
    assert f'id="access-modal-{model_id}"' in page.text


@pytest.mark.asyncio
async def test_runtime_boolean_toggle_round_trips_native_boolean(
    client,
    db_pool,
    web_user,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    key = "memory.search_exclude_archived_enabled"

    enabled = await client.post(
        f"/settings/runtime/{key}",
        data=_csrf_data(client, {"value": "true"}),
    )
    assert enabled.status_code == 303
    assert (await RuntimeSettingsRepository(db_pool).get_setting(org["id"], key))[
        "value"
    ] is True

    disabled = await client.post(
        f"/settings/runtime/{key}",
        data=_csrf_data(client),
    )
    assert disabled.status_code == 303
    assert (await RuntimeSettingsRepository(db_pool).get_setting(org["id"], key))[
        "value"
    ] is False


@pytest.mark.asyncio
async def test_runtime_url_setting_rejects_incomplete_url(
    client,
    db_pool,
    web_user,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)

    resp = await client.post(
        "/settings/runtime/chat.mcp_url",
        data=_csrf_data(client, {"value": "not-a-url"}),
        headers={"Accept": "application/json", "X-Requested-With": "fetch"},
    )

    assert resp.status_code == 400
    assert "complete HTTP or HTTPS URL" in resp.json()["error"]
    assert await RuntimeSettingsRepository(db_pool).get_setting(
        org["id"], "chat.mcp_url"
    ) is None


@pytest.mark.asyncio
async def test_runtime_settings_repository_rejects_wrong_declared_type(
    db_pool,
    web_user,
):
    user, org, _token = web_user
    with pytest.raises(ValueError, match="requires value_type=float"):
        await RuntimeSettingsRepository(db_pool).upsert_setting(
            organization_id=org["id"],
            key="memory.search_vitality_boost_alpha",
            value="0.2",
            value_type="string",
            user_id=user["id"],
        )


@pytest.mark.asyncio
async def test_runtime_settings_database_rejects_mismatched_json_shape(
    db_pool,
    web_user,
):
    user, org, _token = web_user
    with pytest.raises(asyncpg.CheckViolationError):
        async with db_pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO runtime_settings
                       (organization_id, key, value, value_type, created_by, updated_by)
                       VALUES ($1, 'test.invalid_shape', $2::jsonb, 'boolean', $3, $3)""",
                    org["id"],
                    '"not-a-boolean"',
                    user["id"],
                )


@pytest.mark.asyncio
async def test_runtime_setting_reset_json_response(
    client,
    db_pool,
    web_user,
    monkeypatch,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    monkeypatch.setenv("LUCENT_CHAT_MODEL", "env-chat-model")
    runtime_settings.clear_runtime_setting_cache()
    model_id = f"db-chat-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test",
        "DB Chat Model",
        org_id=str(org["id"]),
    )

    await client.post(
        "/settings/runtime/models.chat_model",
        data=_csrf_data(client, {"value": model_id}),
        headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        follow_redirects=False,
    )

    resp = await client.post(
        "/settings/runtime/models.chat_model/reset",
        data=_csrf_data(client),
        headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        follow_redirects=False,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["message"] == "Chat model reset to fallback."
    assert payload["setting"]["source"] == "environment"
    assert payload["setting"]["source_label"] == "From env"
    assert payload["setting"]["display_value"] == "env-chat-model"
    assert payload["setting"]["form_value"] == "env-chat-model"
    repo = RuntimeSettingsRepository(db_pool)
    row = await repo.get_setting(org["id"], "models.chat_model")
    assert row is None


@pytest.mark.asyncio
async def test_runtime_setting_validation_rejects_out_of_range_value(
    client,
    db_pool,
    web_user,
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    runtime_settings.clear_runtime_setting_cache()

    resp = await client.post(
        "/settings/runtime/memory.search_vitality_boost_log_top_n",
        data=_csrf_data(client, {"value": "0"}),
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    repo = RuntimeSettingsRepository(db_pool)
    row = await repo.get_setting(org["id"], "memory.search_vitality_boost_log_top_n")
    assert row is None


def test_runtime_daemon_git_flags_registered(monkeypatch):
    runtime_settings.clear_runtime_setting_cache()
    monkeypatch.setenv("LUCENT_ALLOW_GIT_COMMIT", "true")
    monkeypatch.setenv("LUCENT_ALLOW_GIT_PUSH", "false")

    try:
        assert runtime_settings.daemon_git_commit_allowed() is True
        assert runtime_settings.daemon_git_push_allowed() is False
        assert runtime_settings.get_runtime_setting_definition(
            "daemon.allow_git_commit"
        ) is not None
        assert runtime_settings.get_runtime_setting_definition(
            "daemon.allow_git_push"
        ) is not None
    finally:
        runtime_settings.clear_runtime_setting_cache()


# ---------------------------------------------------------------------------
# Model grant management (access panel on the models settings page)
# ---------------------------------------------------------------------------


async def _model_clearances(db_pool, model_id):
    """Clearances filed on a model's auth id, as (type, principal_id, role)."""
    return await db_pool.fetch(
        """SELECT acl.principal_type, acl.principal_id, acl.role
           FROM auth_clearances acl
           JOIN models m ON m.auth_id = acl.auth_id
           WHERE m.id = $1""",
        model_id,
    )


@pytest.mark.asyncio
async def test_models_grant_and_revoke_org_access(
    client, db_pool, web_user
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    model_id = f"grant-model-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test-provider",
        "Grant Model",
        org_id=str(org["id"]),
    )

    resp = await client.post(
        f"/settings/models/{model_id}/grants",
        data=_csrf_data(client, {"grantee_type": "organization"}),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "success=" in resp.headers["location"]
    rows = await _model_clearances(db_pool, model_id)
    assert (
        "org",
        org["id"],
        "read",
    ) in [(r["principal_type"], r["principal_id"], r["role"]) for r in rows]

    page = await client.get("/settings/models")
    assert page.status_code == 200
    # The inline column shows the state at a glance...
    assert "Manage access" in page.text
    assert f'id="access-modal-{model_id}"' in page.text
    # ...and the per-model modal separates has-access from give-access.
    assert "Who already has access" in page.text
    assert "Give access" in page.text
    assert "Entire organization" in page.text
    # Every revoke form must carry the fields the route requires, and every
    # csrf input must have a real token (the page context supplies it — an
    # empty value is silently rejected on submit).
    assert 'name="csrf_token" value=""' not in page.text

    # Replay the browser flow: take the Remove form exactly as the modal
    # rendered it and submit those fields (a regression here shipped empty
    # inputs once — 422 on every real browser revoke).
    form_region = page.text.split(
        f'/settings/models/{model_id}/grants/revoke">', 1
    )[1]
    granted_type = re.search(r'name="grantee_type" value="([^"]*)"', form_region)
    granted_id = re.search(r'name="grantee_id" value="([^"]*)"', form_region)
    assert granted_type and granted_id
    assert granted_type.group(1) == "org"
    assert granted_id.group(1) == ""

    revoke = await client.post(
        f"/settings/models/{model_id}/grants/revoke",
        data={
            CSRF_FIELD_NAME: client._csrf_token,  # type: ignore[attr-defined]
            "grantee_type": granted_type.group(1),
            "grantee_id": granted_id.group(1),
        },
        follow_redirects=False,
    )
    assert revoke.status_code == 303
    assert "success=" in revoke.headers["location"]
    rows = await _model_clearances(db_pool, model_id)
    assert [r["principal_type"] for r in rows if r["principal_type"] == "org"] == []


@pytest.mark.asyncio
async def test_models_grant_user_and_group_read(
    client, db_pool, web_user
):
    user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    member = await UserRepository(db_pool).create(
        external_id=f"grant-{org['id']}",
        provider="local",
        organization_id=org["id"],
        email=f"grant-{org['id']}@example.com",
        display_name="Grant Member",
        role="member",
    )
    group = await GroupRepository(db_pool).create_group(
        "Grant Group",
        str(org["id"]),
        created_by=str(user["id"]),
    )
    model_id = f"grant-people-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test-provider",
        "Grant People Model",
        org_id=str(org["id"]),
    )

    resp = await client.post(
        f"/settings/models/{model_id}/grants",
        data=_csrf_data(
            client,
            {"grantee_type": "user", "grantee_id": str(member["id"]), "role": "read"},
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = await client.post(
        f"/settings/models/{model_id}/grants",
        data=_csrf_data(
            client,
            {"grantee_type": "group", "grantee_id": str(group["id"])},
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303

    rows = await _model_clearances(db_pool, model_id)
    triples = [
        (r["principal_type"], r["principal_id"], r["role"]) for r in rows
    ]
    assert ("user", member["id"], "read") in triples
    assert ("group", group["id"], "read") in triples

    page = await client.get("/settings/models")
    assert f'id="access-modal-{model_id}"' in page.text
    assert "Grant Member" in page.text
    assert "Grant Group" in page.text
    # The revoke forms inside the modal must repeat the grant's identity
    # (the empty grantee_id is expected for organization rows only).
    assert f'<input type="hidden" name="grantee_id" value="{member["id"]}">' in page.text
    assert f'<input type="hidden" name="grantee_id" value="{group["id"]}">' in page.text

    # A role other than read/write is ignored at the web layer (read enforced).
    weird = await client.post(
        f"/settings/models/{model_id}/grants",
        data=_csrf_data(
            client,
            {"grantee_type": "user", "grantee_id": str(member["id"]), "role": "owner"},
        ),
        follow_redirects=False,
    )
    assert weird.status_code == 303
    rows = await _model_clearances(db_pool, model_id)
    matches = [
        r for r in rows
        if r["principal_type"] == "user" and r["principal_id"] == member["id"]
    ]
    assert len(matches) == 1
    assert matches[0]["role"] == "read"


@pytest.mark.asyncio
async def test_models_grant_unknown_principal_redirects_error(
    client, db_pool, web_user
):
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)
    model_id = f"grant-ghost-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test-provider",
        "Grant Ghost Model",
        org_id=str(org["id"]),
    )

    resp = await client.post(
        f"/settings/models/{model_id}/grants",
        data=_csrf_data(
            client,
            {"grantee_type": "user", "grantee_id": str(uuid4())},
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]


@pytest.mark.asyncio
async def test_models_grant_requires_csrf_and_admin(
    client, db_pool, web_user
):
    """No CSRF → 403; and the default (member) user is rejected by the
    admin gate before anything is granted."""
    _user, org, _token = web_user
    model_id = f"grant-guard-{org['id']}"
    await ModelRepository(db_pool).create_model(
        model_id,
        "test-provider",
        "Grant Guard Model",
        org_id=str(org["id"]),
    )

    no_csrf = await client.post(
        f"/settings/models/{model_id}/grants",
        data={"grantee_type": "organization"},
        follow_redirects=False,
    )
    assert no_csrf.status_code == 403

    non_admin = await client.post(
        f"/settings/models/{model_id}/grants",
        data=_csrf_data(client, {"grantee_type": "organization"}),
        follow_redirects=False,
    )
    assert non_admin.status_code == 403
    assert await _model_clearances(db_pool, model_id) == []


@pytest.mark.asyncio
async def test_models_page_groups_custom_endpoints_under_general_llm(
    client, db_pool, web_user
):
    """A custom endpoint is a general-LLM model source, not a coding harness.

    It used to render directly after the Coding Engines panel with no section
    heading of its own, so it read as part of that panel. It must stay inside
    the "General LLM layer" section, before "Coding Engines".
    """
    _user, org, _token = web_user
    await _promote_web_user(db_pool, web_user)

    page = await client.get("/settings/models")
    assert page.status_code == 200
    html = page.text

    general = html.index("General LLM layer")
    providers = html.index("LLM Providers")
    custom = html.index("<h3 class=\"text-base font-semibold text-gray-900\">Custom endpoints</h3>")
    coding = html.index("Coding Engines")

    # Custom endpoints is a subsection of the general layer...
    assert general < providers < custom
    # ...and it comes before the coding engines, never inside them.
    assert custom < coding
    # The panel is a subsection heading (h3), not a peer of "Coding Engines" (h2).
    assert html.count("<h2 class=\"text-lg font-semibold text-gray-700\">Custom endpoints</h2>") == 0
    # Its add form targets the general LLM engine with the custom provider.
    assert 'name="engine" value="langchain"' in html
    assert 'name="provider" value="custom"' in html
