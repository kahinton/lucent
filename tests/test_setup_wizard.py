"""Tests for the guided provider onboarding wizard orchestration.

The unit tests drive the step machine directly with substituted validator and
discovery seams, so ordering and validation are exercised without a network or
a database. The integration tests (auto-marked by the ``db_pool`` fixture) cover
the only place that writes anything: :func:`finish_setup`, including the rule
that no shared/NULL-organization provider row can be produced.
"""

from __future__ import annotations

from uuid import UUID, uuid4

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
    set_user_password,
)
from lucent.db import OrganizationRepository, UserRepository, get_pool
from lucent.db.backends import BackendRepository
from lucent.db.models import ModelRepository
from lucent.llm.provider_catalog import DiscoveredModelOption, ModelDiscoveryResult
from lucent.services import setup_wizard as wiz
from lucent.services.provider_credentials import ProviderKeyValidation

TEST_PASSWORD = "TestPass1"

# ── Fixtures and helpers ───────────────────────────────────────────────────


@pytest.fixture
def store() -> wiz.SetupWizardStore:
    return wiz.SetupWizardStore()


async def _new_state(store: wiz.SetupWizardStore, *, org: str | None = "org-1"):
    return await store.create(user_id="user-1", organization_id=org)


def _valid(provider: str = "openai", count: int = 3) -> ProviderKeyValidation:
    return ProviderKeyValidation(provider=provider, ok=True, kind="valid", model_count=count)


def _validation(kind: str, provider: str = "openai") -> ProviderKeyValidation:
    return ProviderKeyValidation(provider=provider, ok=False, kind=kind, message=f"{kind}.")


def _async_valid(provider: str = "openai", count: int = 3):
    async def _validator(*_a, **_k):
        return _valid(provider, count)

    return _validator


def _async_validation(kind: str, provider: str = "openai"):
    async def _validator(*_a, **_k):
        return _validation(kind, provider)

    return _validator


def _discovered(*model_ids: str, provider: str = "openai") -> ModelDiscoveryResult:
    options = tuple(
        DiscoveredModelOption(id=model_id, label=model_id.upper()) for model_id in model_ids
    )
    return ModelDiscoveryResult(ok=True, provider=provider, models=options)


def _discovery_failure(kind: str = "network", provider: str = "openai") -> ModelDiscoveryResult:
    return ModelDiscoveryResult(
        ok=False,
        provider=provider,
        error="could not reach provider",
        error_kind=kind,  # type: ignore[arg-type]
    )


async def _advance_to_model(
    store: wiz.SetupWizardStore,
    *,
    models: tuple[str, ...] = ("gpt-test",),
    validator=None,
    discoverer=None,
) -> wiz.SetupWizardState:
    state = await _new_state(store)
    await wiz.choose_provider(store, state.token, "openai")
    await wiz.submit_credentials(
        store,
        state.token,
        "sk-test-key",
        validator=validator or _async_valid(),
    )
    if discoverer is not None:
        await wiz.run_discovery(store, state.token, discoverer=discoverer)
    else:

        async def _ok(*_a, **_k):
            return _discovered(*models)

        await wiz.run_discovery(store, state.token, discoverer=_ok)
    return await wiz.require_state(store, state.token)


class TestProviderStep:
    async def test_unknown_provider_is_rejected(self, store):
        state = await _new_state(store)
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.choose_provider(store, state.token, "no-such-provider")
        assert exc.value.kind == "unknown_provider"
        assert (await store.get(state.token)).step == "provider"

    async def test_ollama_skips_credentials(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "ollama")
        state = await store.get(state.token)
        assert state.step == "discover"
        assert state.auth_kind == "none"
        assert state.provider == "ollama"

    async def test_api_key_provider_requires_credentials_step(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "openai")
        state = await store.get(state.token)
        assert state.step == "credentials"
        assert state.auth_kind == "api_key"

    async def test_custom_provider_requires_base_url(self, store):
        state = await _new_state(store)
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.choose_provider(store, state.token, "custom")
        assert exc.value.kind == "base_url_required"

    async def test_reselecting_provider_resets_downstream(self, store):
        state = await _advance_to_model(store)
        assert state.step == "model"
        await wiz.choose_provider(store, state.token, "openai")
        reset = await store.get(state.token)
        assert reset.step == "credentials"
        assert reset.discovered_models == ()
        assert reset.selected_model_id is None


class TestCredentialStep:
    async def test_missing_key_is_rejected(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "openai")
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.submit_credentials(store, state.token, "   ")
        assert exc.value.kind == "missing_key"
        assert (await store.get(state.token)).step == "credentials"

    async def test_invalid_key_is_rejected_and_not_retained(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "openai")
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.submit_credentials(
                store,
                state.token,
                "sk-wrong",
                validator=_async_validation("invalid_key"),
            )
        assert exc.value.kind == "invalid_key"
        current = await store.get(state.token)
        assert current.step == "credentials"
        assert current.api_key is None

    async def test_valid_key_advances_and_is_never_public(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "openai")
        await wiz.submit_credentials(store, state.token, "sk-good", validator=_async_valid())
        current = await store.get(state.token)
        assert current.step == "discover"
        assert current.api_key == "sk-good"
        assert "sk-good" not in str(current.to_public_dict())

    async def test_unverifiable_key_is_accepted_with_notice(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "openai")
        await wiz.submit_credentials(
            store,
            state.token,
            "sk-unverifiable",
            validator=_async_validation("unsupported"),
        )
        current = await store.get(state.token)
        assert current.step == "discover"
        assert current.credential_verified is False
        assert current.credential_notice

    async def test_credentials_out_of_order_is_rejected(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "ollama")
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.submit_credentials(store, state.token, "sk-late")
        assert exc.value.kind == "out_of_order"
        assert exc.value.status_code == 409


class TestDiscoveryStep:
    async def test_success_advances_to_model(self, store):
        state = await _advance_to_model(store, models=("gpt-a", "gpt-b"))
        assert state.step == "model"
        assert [m.id for m in state.discovered_models] == ["gpt-a", "gpt-b"]
        assert state.manual_entry_allowed is False

    async def test_failure_offers_retry_and_manual_entry(self, store):
        async def _fail(*_a, **_k):
            return _discovery_failure("network")

        state = await _advance_to_model(store, discoverer=_fail)
        assert state.step == "discover"
        assert state.manual_entry_allowed is True
        assert state.discovery_error_kind == "network"

        async def _ok(*_a, **_k):
            return _discovered("gpt-a")

        retried, result = await wiz.run_discovery(store, state.token, discoverer=_ok)
        assert retried.step == "model"
        assert result.ok is True
        assert retried.discovery_error_kind is None

    async def test_empty_provider_list_is_not_a_dead_end(self, store):
        async def _empty(*_a, **_k):
            return ModelDiscoveryResult(ok=True, provider="openai", models=())

        state = await _advance_to_model(store, discoverer=_empty)
        assert state.step == "discover"
        assert state.manual_entry_allowed is True
        assert state.discovery_error_kind == "empty"

    async def test_discovery_out_of_order_is_rejected(self, store):
        state = await _new_state(store)
        await wiz.choose_provider(store, state.token, "openai")
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.run_discovery(store, state.token)
        assert exc.value.kind == "out_of_order"


class TestModelStep:
    async def test_unoffered_model_is_rejected(self, store):
        state = await _advance_to_model(store, models=("gpt-a",))
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.choose_model(store, state.token, "gpt-not-offered")
        assert exc.value.kind == "model_not_offered"
        assert (await store.get(state.token)).step == "model"

    async def test_offered_model_advances_to_finish(self, store):
        state = await _advance_to_model(store, models=("gpt-a",))
        await wiz.choose_model(store, state.token, "gpt-a")
        current = await store.get(state.token)
        assert current.step == "finish"
        assert current.selected_model_id == "gpt-a"

    async def test_manual_entry_is_not_allowed_after_successful_discovery(self, store):
        state = await _advance_to_model(store, models=("gpt-a",))
        with pytest.raises(wiz.SetupWizardError):
            await wiz.choose_model(store, state.token, "gpt-manual", manual=True)

    async def test_manual_entry_allowed_after_failed_discovery(self, store):
        async def _fail(*_a, **_k):
            return _discovery_failure("network")

        state = await _advance_to_model(store, discoverer=_fail)
        await wiz.choose_model(store, state.token, "gpt-manual", manual=True)
        current = await store.get(state.token)
        assert current.step == "finish"
        assert current.selected_model_id == "gpt-manual"

    async def test_finish_before_model_is_rejected(self, store):
        state = await _advance_to_model(store, models=("gpt-a",))
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.finish_setup(None, store, state.token, organization_id="org-1")  # type: ignore[arg-type]
        assert exc.value.kind == "out_of_order"


class TestStateMachineHygiene:
    async def test_refresh_does_not_mutate_state(self, store):
        state = await _advance_to_model(store, models=("gpt-a",))
        first = state.to_public_dict()
        again = await wiz.require_state(store, state.token)
        assert again.to_public_dict() == first

    async def test_expired_wizard_is_reported(self):
        short = wiz.SetupWizardStore(ttl_seconds=-1)
        state = await short.create(user_id="u", organization_id="o")
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.require_state(short, state.token)
        assert exc.value.kind == "no_wizard"
        assert exc.value.status_code == 404

    async def test_finish_without_organization_is_refused(self, store):
        """No organization means no write path at all — never a shared row."""
        state = await _new_state(store, org=None)
        await wiz.choose_provider(store, state.token, "ollama")

        async def _ok(*_a, **_k):
            return _discovered("llama", provider="ollama")

        await wiz.run_discovery(store, state.token, discoverer=_ok)
        await wiz.choose_model(store, state.token, "llama")
        with pytest.raises(wiz.SetupWizardError) as exc:
            await wiz.finish_setup(None, store, state.token)  # type: ignore[arg-type]
        assert exc.value.kind == "no_organization"


# ── Integration: the write path ────────────────────────────────────────────


@pytest_asyncio.fixture
async def secret_provider(db_pool):
    from lucent.secrets.builtin import BuiltinSecretProvider
    from lucent.secrets.registry import SecretRegistry

    provider = BuiltinSecretProvider(db_pool)
    SecretRegistry.register("builtin", provider)
    SecretRegistry.set_default("builtin")
    yield provider
    SecretRegistry.reset()


@pytest_asyncio.fixture
async def tenant(db_pool, clean_test_data):
    prefix = clean_test_data
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}wizard")
    owner = await UserRepository(db_pool).create(
        external_id=f"{prefix}wizardowner",
        provider="local",
        organization_id=org["id"],
        email=f"{prefix}wizardowner@test.com",
        display_name=f"{prefix}Wizard Owner",
        role="owner",
    )
    return org, owner


async def _to_finish(store, *, provider="ollama", models: tuple[str, ...] = ("llama-test",)):
    state = await store.create(user_id="u", organization_id="placeholder")
    await wiz.choose_provider(store, state.token, provider)
    if (await store.get(state.token)).step == "credentials":
        await wiz.submit_credentials(
            store, state.token, "sk-integration", validator=_async_valid(provider)
        )

    async def _ok(*_a, **_k):
        return _discovered(*models, provider=provider)

    await wiz.run_discovery(store, state.token, discoverer=_ok)
    await wiz.choose_model(store, state.token, models[0])
    return state


class TestFinishWrites:
    async def test_ollama_finish_creates_org_owned_backend_and_default(self, db_pool, tenant):
        org, owner = tenant
        store = wiz.SetupWizardStore()
        state = await _to_finish(store)

        result = await wiz.finish_setup(
            db_pool,
            store,
            state.token,
            organization_id=str(org["id"]),
            user_id=str(owner["id"]),
        )

        assert result["backend_created"] is True
        backend = await BackendRepository(db_pool).get(result["backend_id"], org_id=str(org["id"]))
        assert backend is not None
        assert backend["organization_id"] == UUID(str(org["id"]))
        assert backend["provider"] == "ollama"
        assert backend["engine"] == "langchain"

        model = await ModelRepository(db_pool).get_model(result["model_id"])
        assert model is not None
        assert model["organization_id"] == UUID(str(org["id"]))
        assert model["is_enabled"] is True

        from lucent.settings import get_runtime_setting

        assert (
            get_runtime_setting("models.default_model", organization_id=org["id"])
            == result["model_id"]
        )

    async def test_equivalent_backend_is_reused_not_duplicated(self, db_pool, tenant):
        org, owner = tenant
        existing = await BackendRepository(db_pool).create(
            name="pre-existing-ollama",
            engine="langchain",
            provider="ollama",
            config={"base_url": "http://localhost:11434"},
            org_id=str(org["id"]),
        )
        store = wiz.SetupWizardStore()
        state = await _to_finish(store)

        result = await wiz.finish_setup(
            db_pool,
            store,
            state.token,
            organization_id=str(org["id"]),
            user_id=str(owner["id"]),
        )

        assert result["backend_created"] is False
        assert result["backend_id"] == str(existing["id"])
        rows = await BackendRepository(db_pool).list(
            org_id=str(org["id"]), engine="langchain", provider="ollama"
        )
        assert len(rows) == 1

    async def test_finish_is_idempotent(self, db_pool, tenant):
        org, owner = tenant
        store = wiz.SetupWizardStore()
        state = await _to_finish(store)

        first = await wiz.finish_setup(
            db_pool, store, state.token, organization_id=str(org["id"]), user_id=str(owner["id"])
        )
        second = await wiz.finish_setup(
            db_pool, store, state.token, organization_id=str(org["id"]), user_id=str(owner["id"])
        )
        assert second == first
        rows = await BackendRepository(db_pool).list(
            org_id=str(org["id"]), engine="langchain", provider="ollama"
        )
        assert len(rows) == 1

    async def test_api_key_finish_stores_credential_for_the_org(
        self, db_pool, tenant, secret_provider
    ):
        org, owner = tenant
        from lucent.services.provider_credentials import read_provider_api_key

        store = wiz.SetupWizardStore()
        state = await _to_finish(store, provider="openai", models=("gpt-test",))

        await wiz.finish_setup(
            db_pool, store, state.token, organization_id=str(org["id"]), user_id=str(owner["id"])
        )

        stored = await read_provider_api_key(
            "openai",
            organization_id=str(org["id"]),
            secret_provider=secret_provider,
        )
        assert stored == "sk-integration"

    async def test_abandoned_setup_writes_nothing(self, db_pool, tenant):
        org, _owner = tenant
        store = wiz.SetupWizardStore()
        await _to_finish(store)  # reaches finish, never commits

        rows = await BackendRepository(db_pool).list(org_id=str(org["id"]))
        assert rows == []

        from lucent.settings import get_runtime_setting

        assert get_runtime_setting("models.default_model", organization_id=org["id"]) != (
            "llama-test"
        )

    async def test_failed_finish_rolls_back_a_new_backend(self, db_pool, tenant, monkeypatch):
        org, owner = tenant
        store = wiz.SetupWizardStore()
        state = await _to_finish(store)

        from lucent.services import org_settings

        async def _boom(*_a, **_k):
            raise RuntimeError("settings write failed")

        monkeypatch.setattr(org_settings, "update_setting", _boom)

        with pytest.raises(RuntimeError):
            await wiz.finish_setup(
                db_pool,
                store,
                state.token,
                organization_id=str(org["id"]),
                user_id=str(owner["id"]),
            )

        rows = await BackendRepository(db_pool).list(
            org_id=str(org["id"]), engine="langchain", provider="ollama"
        )
        assert rows == []
        # Still on finish, so the operator can retry the step.
        assert (await store.get(state.token)).step == "finish"

    async def test_no_shared_organization_provider_row_is_produced(self, db_pool, tenant):
        """The whole point: this path can never write a NULL-org provider row."""
        org, owner = tenant
        prefix = f"sharedcheck_{uuid4().hex[:8]}_"

        async with db_pool.acquire() as conn:
            backends_before = await conn.fetchval(
                "SELECT count(*) FROM backends WHERE organization_id IS NULL"
            )
            models_before = await conn.fetchval(
                "SELECT count(*) FROM models WHERE organization_id IS NULL"
            )

        store = wiz.SetupWizardStore()
        state = await _to_finish(store, provider="ollama", models=(f"{prefix}model",))
        result = await wiz.finish_setup(
            db_pool, store, state.token, organization_id=str(org["id"]), user_id=str(owner["id"])
        )

        async with db_pool.acquire() as conn:
            backends_after = await conn.fetchval(
                "SELECT count(*) FROM backends WHERE organization_id IS NULL"
            )
            models_after = await conn.fetchval(
                "SELECT count(*) FROM models WHERE organization_id IS NULL"
            )
            backend_org = await conn.fetchval(
                "SELECT organization_id FROM backends WHERE id = $1",
                UUID(result["backend_id"]),
            )
            model_org = await conn.fetchval(
                "SELECT organization_id FROM models WHERE id = $1", result["model_id"]
            )

        assert backends_after == backends_before
        assert models_after == models_before
        assert backend_org == UUID(str(org["id"]))
        assert model_org == UUID(str(org["id"]))


# ── Integration: routes ────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def wizard_client(db_pool, clean_test_data):
    """Authenticated owner client with a session and CSRF cookie."""
    prefix = clean_test_data
    org = await OrganizationRepository(db_pool).create(name=f"{prefix}routes")
    user = await UserRepository(db_pool).create(
        external_id=f"{prefix}routesowner",
        provider="basic",
        organization_id=org["id"],
        email=f"{prefix}routesowner@test.com",
        display_name=f"{prefix}Routes Owner",
        role="owner",
    )
    await set_user_password(db_pool, user["id"], TEST_PASSWORD)
    session = await create_session(db_pool, user["id"])
    csrf = f"csrf-{uuid4().hex}"

    await wiz.wizard_store.clear()
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: session, CSRF_COOKIE_NAME: csrf},
    ) as client:
        client._csrf = csrf  # type: ignore[attr-defined]
        yield client, org, user
    await wiz.wizard_store.clear()


def _form(client, **extra) -> dict:
    return {CSRF_FIELD_NAME: client._csrf, **extra}  # type: ignore[attr-defined]


def _remember_wizard(client, response) -> None:
    """Store the wizard cookie the way a browser's jar would.

    The cookie is Secure by default, and httpx correctly refuses to replay a
    Secure cookie over ``http://test``; a real browser on HTTPS would keep it.
    """
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{wiz.WIZARD_COOKIE_NAME}="):
            value = header.split(";", 1)[0].split("=", 1)[1]
            # A domain-less entry matches every host, which is how the
            # session/CSRF cookies in the fixture are seeded too.
            client.cookies.set(wiz.WIZARD_COOKIE_NAME, value)


class TestWizardRoutes:
    async def test_full_happy_path(self, wizard_client, monkeypatch):
        client, org, user = wizard_client

        async def _ok(*_a, **_k):
            return _discovered("route-model", provider="ollama")

        monkeypatch.setattr(wiz, "_discover", _ok)

        resp = await client.get("/setup/wizard")
        _remember_wizard(client, resp)
        assert resp.status_code == 200
        body = resp.json()
        assert body["step"] == "provider"
        assert any(p["id"] == "ollama" for p in body["providers"])

        resp = await client.post("/setup/wizard/provider", data=_form(client, provider="ollama"))
        _remember_wizard(client, resp)
        assert resp.status_code == 200
        assert resp.json()["step"] == "discover"

        resp = await client.post("/setup/wizard/discover", data=_form(client))
        _remember_wizard(client, resp)
        assert resp.status_code == 200
        assert resp.json()["step"] == "model"

        resp = await client.post("/setup/wizard/model", data=_form(client, model_id="route-model"))
        _remember_wizard(client, resp)
        assert resp.status_code == 200
        assert resp.json()["step"] == "finish"

        resp = await client.post("/setup/wizard/finish", data=_form(client))
        assert resp.status_code == 200
        assert resp.json()["completed"] is True

        rows = await BackendRepository(await get_pool()).list(
            org_id=str(org["id"]), engine="langchain", provider="ollama"
        )
        assert len(rows) == 1
        assert rows[0]["organization_id"] == UUID(str(org["id"]))

    async def test_out_of_order_step_is_rejected(self, wizard_client):
        client, _org, _user = wizard_client
        resp = await client.post("/setup/wizard/model", data=_form(client, model_id="anything"))
        assert resp.status_code == 409
        assert resp.json()["error"]["kind"] == "out_of_order"

    async def test_unknown_provider_is_rejected(self, wizard_client):
        client, _org, _user = wizard_client
        resp = await client.post("/setup/wizard/provider", data=_form(client, provider="bogus"))
        assert resp.status_code == 400
        assert resp.json()["error"]["kind"] == "unknown_provider"

    async def _start(self, client):
        resp = await client.get("/setup/wizard")
        _remember_wizard(client, resp)
        assert resp.status_code == 200
        return client

    async def test_credentials_require_a_key(self, wizard_client):
        client, _org, _user = wizard_client
        await self._start(client)
        resp = await client.post("/setup/wizard/provider", data=_form(client, provider="openai"))
        _remember_wizard(client, resp)
        assert resp.json()["step"] == "credentials"

        resp = await client.post("/setup/wizard/credentials", data=_form(client, api_key=""))
        assert resp.status_code == 400
        assert resp.json()["error"]["kind"] == "missing_key"

    async def test_invalid_key_is_rejected(self, wizard_client, monkeypatch):
        client, _org, _user = wizard_client
        await self._start(client)
        resp = await client.post("/setup/wizard/provider", data=_form(client, provider="openai"))
        _remember_wizard(client, resp)

        async def _invalid(*_a, **_k):
            return _validation("invalid_key")

        monkeypatch.setattr(wiz, "_validate_key", _invalid)
        resp = await client.post(
            "/setup/wizard/credentials", data=_form(client, api_key="sk-wrong")
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["kind"] == "invalid_key"

    async def test_discovery_failure_returns_retry_and_manual_path(
        self, wizard_client, monkeypatch
    ):
        client, _org, _user = wizard_client
        await self._start(client)
        resp = await client.post("/setup/wizard/provider", data=_form(client, provider="ollama"))
        _remember_wizard(client, resp)

        async def _fail(*_a, **_k):
            return _discovery_failure("network", provider="ollama")

        monkeypatch.setattr(wiz, "_discover", _fail)
        resp = await client.post("/setup/wizard/discover", data=_form(client))
        assert resp.status_code == 200
        body = resp.json()
        assert body["step"] == "discover"
        assert body["manual_entry_allowed"] is True
        assert body["discovery_error"]["kind"] == "network"

    async def test_model_not_offered_is_rejected(self, wizard_client, monkeypatch):
        client, _org, _user = wizard_client
        await self._start(client)
        resp = await client.post("/setup/wizard/provider", data=_form(client, provider="ollama"))
        _remember_wizard(client, resp)

        async def _ok(*_a, **_k):
            return _discovered("offered-model", provider="ollama")

        monkeypatch.setattr(wiz, "_discover", _ok)
        resp = await client.post("/setup/wizard/discover", data=_form(client))
        _remember_wizard(client, resp)
        assert resp.json()["step"] == "model"

        resp = await client.post(
            "/setup/wizard/model", data=_form(client, model_id="never-offered")
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["kind"] == "model_not_offered"
