"""End-to-end integration test for a genuinely fresh Lucent install.

``tests/conftest.py`` provisions a baseline human owner in the shared test
database so every other web suite sees a *provisioned* instance (``is_first_run``
False). The guided onboarding wizard only exists on an instance that has never
been set up, so it cannot be exercised there. This module provisions its own
**scratch database** on the disposable test PostgreSQL server (port 5434 — never
the live ``lucent`` database on 5433), points the process pool at it, boots the
real FastAPI app against it with zero human users, and walks the first-run path:

    fresh boot -> 303 /setup -> create the first owner -> /setup/wizard
    -> provider -> credentials (mocked provider) -> discover -> model -> finish
    -> org-owned backend + default model -> a first chat routed through them

A second pass forces the Ollama probe to report the daemon down and asserts the
wizard still offers — and completes through — an API-key provider instead of
failing.

A third test pins a defect observed while building this: on a pristine database
the *web* first-run ``/setup`` page offers no model choices, so the initial owner
cannot be created and the wizard is unreachable. See its docstring for the exact
failure and source locations.

Safety: every test gets a throwaway database. The module swaps the process-global
pool onto it and restores the original pool in teardown, then drops the scratch
database. It never opens the live application database and never mutates the
shared test database.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    SESSION_COOKIE_NAME,
    create_session,
)
from lucent.db import get_pool
from lucent.db.backends import BackendRepository
from lucent.db.models import ModelRepository
from lucent.llm.provider_catalog import (
    DiscoveredModelOption,
    ModelDiscoveryResult,
    ProviderAvailability,
)
from lucent.services import setup_wizard as wiz
from lucent.services.provider_credentials import (
    ProviderKeyValidation,
    read_provider_api_key,
)

TEST_PASSWORD = "TestPass1"
WIZARD_COOKIE_NAME = wiz.WIZARD_COOKIE_NAME

#: A model id that does not collide with any shipped seed row, so the wizard's
#: finish step must create a fresh org-owned model bound to its own backend
#: rather than reusing/being satisfied by a catalog row.
CHAT_MODEL_ID = "onboarding-chat-model"
#: The API fallback model used when Ollama is reported unavailable.
FALLBACK_MODEL_ID = "api-fallback-model"

MOCK_API_KEY = "sk-fresh-install-not-real"


# ── Scratch database ───────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def scratch_db(db_pool):
    """A brand-new, migrated database on the disposable test server.

    ``db_pool`` is requested only so the test classifies as ``integration`` and
    the test server is known to be up; the scratch database is created and
    dropped here. The process-global pool is swapped onto it, because the app's
    routes resolve the pool through ``lucent.db.get_pool()``.
    """
    import lucent.db.pool as pool_module
    from lucent.db.pool import init_db
    from lucent.secrets.builtin import BuiltinSecretProvider
    from lucent.secrets.registry import SecretRegistry

    admin_url = os.environ["DATABASE_URL"]
    parts = urlsplit(admin_url)
    scratch_name = f"lucent_scratch_{uuid.uuid4().hex[:12]}"

    admin = await asyncpg.connect(admin_url)
    await admin.execute(f'CREATE DATABASE "{scratch_name}"')

    scratch_url = urlunsplit(parts._replace(path=f"/{scratch_name}"))
    original_pool = pool_module._pool
    pool_module._pool = None
    scratch = None
    try:
        scratch = await init_db(scratch_url)
        # The finish step writes the provider key through the configured secret
        # provider; bind the real built-in provider to this scratch database.
        SecretRegistry.register("builtin", BuiltinSecretProvider(scratch))
        SecretRegistry.set_default("builtin")
        await wiz.wizard_store.clear()
        yield scratch
    finally:
        await wiz.wizard_store.clear()
        try:
            SecretRegistry.reset()
        except Exception:  # noqa: BLE001 — teardown must not mask the test result
            pass
        if scratch is not None:
            await scratch.close()
        pool_module._pool = original_pool
        await admin.execute(f'DROP DATABASE IF EXISTS "{scratch_name}" WITH (FORCE)')
        await admin.close()


# ── Clients and cookie handling ────────────────────────────────────────────

# Cookies are marked Secure by default (``SECURE_COOKIES`` is true unless the
# environment opts out). httpx over ``http://`` will not replay a Secure cookie,
# so each Set-Cookie is extracted and re-seeded non-Secure in the client jar,
# exactly as a browser on HTTPS would carry it.
def _remember_cookies(client: httpx.AsyncClient, response: httpx.Response, *names: str) -> None:
    for header in response.headers.get_list("set-cookie"):
        for name in names:
            if header.startswith(f"{name}="):
                value = header.split(";", 1)[0].split("=", 1)[1]
                client.cookies.set(name, value)
                if name == CSRF_COOKIE_NAME:
                    client._csrf = value  # type: ignore[attr-defined]


def _form(client: httpx.AsyncClient, **extra: object) -> dict[str, object]:
    return {CSRF_FIELD_NAME: client._csrf, **extra}  # type: ignore[attr-defined]


@pytest_asyncio.fixture
async def web_client(scratch_db):
    """An ASGI client with a seeded CSRF cookie, not yet authenticated."""
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    csrf = f"csrf-{uuid.uuid4().hex}"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        client._csrf = csrf  # type: ignore[attr-defined]
        yield client


async def _provision_first_owner(scratch_db):
    """Create the first human owner through the supported clean-install path.

    ``bootstrap.provision_instance`` is what ``LUCENT_BOOTSTRAP_ON_STARTUP`` and
    the ``python -m lucent.bootstrap`` CLI call. It creates the org + owner,
    adopts one registry model so the instance is usable, and mints a key. It does
    not depend on the web setup page's model picker.
    """
    from lucent import bootstrap

    result = await bootstrap.provision_instance(
        scratch_db,
        display_name="Fresh Install Owner",
        email="fresh-owner@example.test",
        password=TEST_PASSWORD,
    )
    session = await create_session(scratch_db, result.user["id"])
    return result.organization, result.user, session


def _mock_provider_steps(monkeypatch, *, model_id: str, provider: str = "openai") -> None:
    """Substitute the two network seams: key validation and model discovery."""

    async def _valid(*_args, **_kwargs):
        return ProviderKeyValidation(provider=provider, ok=True, kind="valid", model_count=1)

    async def _discover(*_args, **_kwargs):
        return ModelDiscoveryResult(
            ok=True,
            provider=provider,
            models=(
                DiscoveredModelOption(
                    id=model_id,
                    label="Onboarding Chat Model",
                    context_window=8192,
                ),
            ),
        )

    monkeypatch.setattr(wiz, "_validate_key", _valid)
    monkeypatch.setattr(wiz, "_discover", _discover)


# ── Happy path ──────────────────────────────────────────────────────────────


async def test_fresh_install_wizard_flow_drives_the_first_chat(
    scratch_db, web_client, monkeypatch
):
    from lucent.auth_providers import is_first_run
    from lucent.llm.engine_resolution import resolve_engine
    from lucent.model_registry import get_model
    from lucent.settings import get_runtime_setting

    # 1. The database really is an unconfigured instance: no human users exist.
    assert await is_first_run(scratch_db) is True
    human_users = await scratch_db.fetchval(
        "SELECT count(*) FROM users "
        "WHERE role <> 'daemon' "
        "  AND COALESCE(external_id, '') NOT LIKE '%-service%' "
        "  AND COALESCE(email, '') NOT LIKE '%@lucent.local'"
    )
    assert human_users == 0, "a scratch database must start with zero human users"

    # 2. First boot redirects every protected entrypoint to /setup.
    resp = await web_client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/setup"

    resp = await web_client.get("/setup/wizard", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/setup"

    # 3. Provision the first owner (supported clean-install path) and log in.
    org, user, session = await _provision_first_owner(scratch_db)
    org_id = str(org["id"])
    web_client.cookies.set(SESSION_COOKIE_NAME, session)

    # 4. Open the wizard. It must start on the provider chooser and offer both
    #    the local engine and API-key providers — availability is reported, not
    #    assumed.
    resp = await web_client.get("/setup/wizard", headers={"accept": "application/json"})
    _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
    assert resp.status_code == 200, resp.text[:800]
    body = resp.json()
    assert body["step"] == "provider"
    provider_ids = {entry["id"] for entry in body["providers"]}
    assert {"openai", "ollama"} <= provider_ids, provider_ids

    # 5. Choose an API-key provider; its credentials step must be required.
    _mock_provider_steps(monkeypatch, model_id=CHAT_MODEL_ID)

    resp = await web_client.post(
        "/setup/wizard/provider", data=_form(web_client, provider="openai")
    )
    _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
    assert resp.status_code == 200, resp.text[:800]
    assert resp.json()["step"] == "credentials"

    # 6. Submit the (mocked) credential. The key must never be echoed back.
    resp = await web_client.post(
        "/setup/wizard/credentials", data=_form(web_client, api_key=MOCK_API_KEY)
    )
    _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
    assert resp.status_code == 200, resp.text[:800]
    assert resp.json()["step"] == "discover"
    assert resp.json()["credential_verified"] is True
    assert MOCK_API_KEY not in resp.text

    # 7. Discover models (mocked provider response).
    resp = await web_client.post("/setup/wizard/discover", data=_form(web_client))
    _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
    assert resp.status_code == 200, resp.text[:800]
    discovered = resp.json()
    assert discovered["step"] == "model"
    assert [m["id"] for m in discovered["discovered_models"]] == [CHAT_MODEL_ID]

    # 8. Select the default model.
    resp = await web_client.post(
        "/setup/wizard/model", data=_form(web_client, model_id=CHAT_MODEL_ID)
    )
    _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
    assert resp.status_code == 200, resp.text[:800]
    assert resp.json()["step"] == "finish"

    # 9. Finish: the only step that writes.
    resp = await web_client.post("/setup/wizard/finish", data=_form(web_client))
    assert resp.status_code == 200, resp.text[:800]
    finished = resp.json()
    assert finished["completed"] is True
    result = finished["result"]
    assert result["provider"] == "openai"
    assert result["engine"] == "langchain"

    # 10. The write is exactly what the task promises: an org-owned backend, an
    #     org-owned enabled model, the org default, and a stored credential.
    backend = await BackendRepository(scratch_db).get(result["backend_id"], org_id=org_id)
    assert backend is not None
    assert str(backend["organization_id"]) == org_id
    assert backend["provider"] == "openai"
    assert backend["engine"] == "langchain"
    assert (backend["config"] or {}).get("model") == CHAT_MODEL_ID

    model_row = await ModelRepository(scratch_db).get_model(result["model_id"])
    assert model_row is not None
    assert str(model_row["organization_id"]) == org_id
    assert model_row["is_enabled"] is True

    default_model = get_runtime_setting("models.default_model", organization_id=org_id)
    assert default_model == result["model_id"]

    stored_key = await read_provider_api_key("openai", organization_id=org_id)
    assert stored_key == MOCK_API_KEY

    # 11. The configured default actually reaches a chat: resolution goes
    #     through the wizard's backend, the model is accessible to the owner,
    #     and the engine runs a turn on that model.
    assert get_model(default_model) is not None
    resolution = await resolve_engine(default_model, org_id=org_id, pool=scratch_db)
    assert resolution.source == "model_backend", resolution.source
    assert str(resolution.backend["id"]) == result["backend_id"]
    assert resolution.engine.name == "langchain"

    from lucent.api.routers.chat import _can_user_access_model

    user_row = await scratch_db.fetchrow("SELECT id, organization_id FROM users WHERE id = $1", user["id"])
    assert await _can_user_access_model(user_row, scratch_db, default_model) is True

    import lucent.llm.langchain_engine as langchain_engine
    from langchain_core.messages import AIMessage

    asked: dict[str, str] = {}

    class _FakeChatModel:
        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, _messages):
            return AIMessage(content="Answer from the first chat.")

    async def _fake_get_chat_model(model_id, **_kwargs):
        asked["model"] = model_id
        return _FakeChatModel()

    monkeypatch.setattr(langchain_engine, "_get_chat_model", _fake_get_chat_model)

    reply = await resolution.engine.run_session(
        model=default_model,
        system_message="You are Lucent.",
        prompt="Hello, this is the first chat.",
    )
    assert reply == "Answer from the first chat."
    assert asked["model"] == default_model

    # Confirm the app pool is still the scratch database while we assert.
    assert await get_pool() is scratch_db


# ── Ollama-unavailable branch ───────────────────────────────────────────────


async def test_ollama_unavailable_degrades_to_api_providers(scratch_db, web_client, monkeypatch):
    org, user, session = await _provision_first_owner(scratch_db)
    web_client.cookies.set(SESSION_COOKIE_NAME, session)

    async def _probe(entry, *, base_url=None, credential_present=None, timeout=0.0):
        if entry.id == "ollama":
            return ProviderAvailability(
                provider="ollama",
                kind=entry.availability_kind,
                available=False,
                status="not_running",
                detail="Connection refused to the local Ollama endpoint.",
            )
        if entry.availability_kind == "credential":
            return ProviderAvailability(
                provider=entry.id,
                kind=entry.availability_kind,
                available=False,
                status="not_configured",
                detail="No credential is configured for this provider.",
            )
        return ProviderAvailability(
            provider=entry.id,
            kind=entry.availability_kind,
            available=False,
            status="unavailable",
            detail="",
        )

    monkeypatch.setattr(wiz, "probe_provider_availability", _probe)

    # The chooser must render — not raise — with Ollama down.
    resp = await web_client.get("/setup/wizard", headers={"accept": "application/json"})
    _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
    assert resp.status_code == 200, resp.text[:800]
    providers = {entry["id"]: entry for entry in resp.json()["providers"]}

    ollama = providers["ollama"]
    assert ollama["availability"]["available"] is False
    assert ollama["availability"]["status"] == "not_running"
    assert ollama["availability"]["detail"]

    api_providers = [entry for entry in providers.values() if entry["auth_kind"] == "api_key"]
    assert api_providers, "the wizard must still offer API-key providers when Ollama is down"
    assert "openai" in {entry["id"] for entry in api_providers}

    # And the flow must complete through one of them.
    _mock_provider_steps(monkeypatch, model_id=FALLBACK_MODEL_ID)

    steps = (
        ("provider", {"provider": "openai"}, "credentials"),
        ("credentials", {"api_key": "sk-ollama-down"}, "discover"),
        ("discover", {}, "model"),
        ("model", {"model_id": FALLBACK_MODEL_ID}, "finish"),
    )
    for route, data, expected_step in steps:
        resp = await web_client.post(f"/setup/wizard/{route}", data=_form(web_client, **data))
        _remember_cookies(web_client, resp, WIZARD_COOKIE_NAME)
        assert resp.status_code == 200, resp.text[:800]
        assert resp.json()["step"] == expected_step, resp.text[:800]

    resp = await web_client.post("/setup/wizard/finish", data=_form(web_client))
    assert resp.status_code == 200, resp.text[:800]
    result = resp.json()["result"]
    assert result["provider"] == "openai"

    backend = await BackendRepository(scratch_db).get(result["backend_id"], org_id=str(org["id"]))
    assert backend is not None
    assert backend["provider"] == "openai"
    assert backend["engine"] == "langchain"


# ── Known defect in the web first-run page ──────────────────────────────────


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "KNOWN DEFECT: on a pristine database the web /setup page offers zero model "
        "choices and POST /setup returns 400 'Select at least one model to continue.', "
        "so the first owner cannot be created and /setup/wizard is unreachable. "
        "bootstrap.list_initial_setup_models (src/lucent/bootstrap.py:107-125) falls back "
        "to ModelDiscoveryService(pool).sync() with no tenant scope, which raises "
        "TenantScopeError at src/lucent/db/models.py:385 (scoped_acquire with org_id=None); "
        "migration 088 disabled every seed model, so the initial list is empty."
    ),
)
async def test_web_setup_creates_first_owner_on_a_clean_instance(scratch_db, web_client):
    from lucent import bootstrap
    from lucent.auth_providers import is_first_run

    assert await is_first_run(scratch_db) is True
    resp = await web_client.get("/", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/setup"

    resp = await web_client.get("/setup")
    assert resp.status_code == 200

    # What an operator on a clean machine actually gets: no selectable models,
    # so the account form cannot be submitted.
    seed_choices = await bootstrap.list_initial_setup_models(scratch_db)
    assert seed_choices, "a clean instance should offer at least one model during setup"

    resp = await web_client.post(
        "/setup",
        data=_form(
            web_client,
            display_name="Clean Instance Owner",
            email="clean@example.test",
            password=TEST_PASSWORD,
            password_confirm=TEST_PASSWORD,
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text[:800]
    assert "Select at least one model" not in resp.text
