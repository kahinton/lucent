"""Tests for the onboarding provider-credential write/read path.

The guarantees under test are the security ones, not the happy path alone:

* the plaintext key never reaches a database column (the builtin provider
  encrypts before the repository sees it),
* no file is written, so it cannot land in ``.env`` or a scratch file,
* no log line, exception, or public projection carries it,
* validation distinguishes a rejected key from an unreachable network and from
  a provider-side fault, and redacts on the way out.
"""

from __future__ import annotations

import builtins
import dataclasses
import json
import logging
import pathlib
import traceback

import httpx
import pytest

from lucent.llm import provider_catalog as pc
from lucent.secrets import SecretScope
from lucent.secrets.base import SecretProvider
from lucent.secrets.builtin import BuiltinSecretProvider
from lucent.services import provider_credentials

ORG = "11111111-1111-1111-1111-111111111111"
OTHER_ORG = "22222222-2222-2222-2222-222222222222"
KEY = "sk-test-very-secret-onboarding-key"


class _MemorySecretProvider(SecretProvider):
    """Minimal in-memory provider; keys are indexed by canonical key + org."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], str] = {}
        self.scopes: dict[tuple[str, str], SecretScope] = {}

    async def get(self, key: str, scope: SecretScope) -> str | None:
        return self.rows.get((key, scope.organization_id))

    async def set(self, key: str, value: str, scope: SecretScope) -> None:
        self.rows[(key, scope.organization_id)] = value
        self.scopes[(key, scope.organization_id)] = scope

    async def delete(self, key: str, scope: SecretScope) -> bool:
        return self.rows.pop((key, scope.organization_id), None) is not None

    async def list_keys(self, scope: SecretScope) -> list[str]:
        return [
            key for (key, organization_id) in self.rows if organization_id == scope.organization_id
        ]


class _RecordingRepository:
    """Captures what the builtin provider would hand to Postgres."""

    def __init__(self, pool) -> None:
        self.rows: list[tuple[str, bytes, SecretScope]] = []

    async def upsert_encrypted_value(
        self, key: str, encrypted_value: bytes, scope: SecretScope
    ) -> None:
        self.rows.append((key, encrypted_value, scope))


def _install_dispatch(monkeypatch, handler):
    """Route the catalog's model-list call through a mock transport."""
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        pc,
        "_make_client",
        lambda timeout: httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(timeout)),
    )


# ── Write path: reference, scoping, rotation ───────────────────────────────


async def test_store_returns_a_reference_and_never_the_key():
    store = _MemorySecretProvider()

    reference = await provider_credentials.store_provider_api_key(
        ORG, "openai", KEY, secret_provider=store
    )

    assert reference.provider == "openai"
    assert reference.reference == "secret://model_providers.openai.api_key"
    assert reference.configured is True
    assert KEY not in repr(reference)
    assert KEY not in json.dumps(reference.to_public_dict())
    assert KEY not in json.dumps(dataclasses.asdict(reference))


async def test_store_is_scoped_to_the_calling_organization():
    store = _MemorySecretProvider()

    await provider_credentials.store_provider_api_key(ORG, "openai", KEY, secret_provider=store)

    stored_scope = store.scopes[("model_providers.openai.api_key", ORG)]
    assert stored_scope.system_managed is True
    assert stored_scope.owner_user_id is None
    assert stored_scope.owner_group_id is None
    assert (
        await provider_credentials.read_provider_api_key(
            "openai", organization_id=ORG, secret_provider=store
        )
        == KEY
    )
    assert (
        await provider_credentials.read_provider_api_key(
            "openai", organization_id=OTHER_ORG, secret_provider=store
        )
        is None
    )


async def test_rotation_overwrites_in_place_without_a_stale_secret():
    store = _MemorySecretProvider()

    # Aliases resolve to the same canonical provider key, so a rotation under a
    # different spelling must replace the row rather than add one.
    await provider_credentials.store_provider_api_key(
        ORG, "gemini", "old-key", secret_provider=store
    )
    await provider_credentials.store_provider_api_key(
        ORG, "google", "new-key", secret_provider=store
    )

    assert len(store.rows) == 1
    assert store.rows[("model_providers.google.api_key", ORG)] == "new-key"
    assert (
        await provider_credentials.read_provider_api_key(
            "google", organization_id=ORG, secret_provider=store
        )
        == "new-key"
    )
    assert "old-key" not in store.rows.values()


async def test_store_rejects_an_unknown_provider_without_echoing_the_key():
    store = _MemorySecretProvider()

    with pytest.raises(provider_credentials.ProviderCredentialError) as excinfo:
        await provider_credentials.store_provider_api_key(
            ORG, "not-a-provider", KEY, secret_provider=store
        )

    assert KEY not in str(excinfo.value)
    assert store.rows == {}


async def test_store_rejects_an_empty_key_before_writing():
    store = _MemorySecretProvider()

    with pytest.raises(provider_credentials.ProviderCredentialError):
        await provider_credentials.store_provider_api_key(
            ORG, "openai", "   ", secret_provider=store
        )

    assert store.rows == {}


# ── Guarantee: no plaintext in a database column ───────────────────────────


async def test_builtin_provider_encrypts_before_the_repository_sees_it(monkeypatch):
    recorder = _RecordingRepository(None)
    monkeypatch.setattr("lucent.db.secrets.SecretRepository", lambda pool: recorder)
    builtin = BuiltinSecretProvider(pool=None, secret_key="unit-test-secret-key")

    await provider_credentials.store_provider_api_key(ORG, "openai", KEY, secret_provider=builtin)

    assert len(recorder.rows) == 1
    key_name, ciphertext, scope = recorder.rows[0]
    assert key_name == "model_providers.openai.api_key"
    assert scope.organization_id == ORG
    assert isinstance(ciphertext, bytes)
    # What would be written to the BYTEA column contains no plaintext.
    assert KEY.encode() not in ciphertext
    assert KEY not in ciphertext.decode("latin-1", errors="ignore")
    # And the ciphertext is still the right value once decrypted.
    assert builtin.decrypt_value(ciphertext) == KEY


# ── Guarantee: the key never lands in a file ───────────────────────────────


async def test_write_and_read_never_touch_the_filesystem(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("EXISTING_SETTING=1\n")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    real_open = builtins.open
    real_path_open = pathlib.Path.open

    def guarded_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            raise AssertionError(f"unexpected file write: {file}")
        return real_open(file, mode, *args, **kwargs)

    def guarded_path_open(self, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            raise AssertionError(f"unexpected file write: {self}")
        return real_path_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(pathlib.Path, "open", guarded_path_open)
    monkeypatch.setattr(
        pathlib.Path,
        "write_text",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected write_text")),
    )
    monkeypatch.setattr(
        pathlib.Path,
        "write_bytes",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected write_bytes")),
    )

    store = _MemorySecretProvider()
    await provider_credentials.store_provider_api_key(ORG, "openai", KEY, secret_provider=store)
    await provider_credentials.read_provider_api_key(
        "openai", organization_id=ORG, secret_provider=store
    )

    monkeypatch.undo()
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
    assert KEY not in env_file.read_text()


# ── Guarantee: no key in logs, exceptions, or public projections ───────────


async def test_key_never_appears_in_a_log_line(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG, logger="lucent")
    store = _MemorySecretProvider()
    _install_dispatch(
        monkeypatch, lambda request: httpx.Response(401, json={"error": "unauthorized"})
    )

    await provider_credentials.store_provider_api_key(ORG, "openai", KEY, secret_provider=store)
    await provider_credentials.read_provider_api_key(
        "openai", organization_id=ORG, secret_provider=store
    )
    await provider_credentials.validate_provider_api_key("openai", KEY)

    assert caplog.text
    assert KEY not in caplog.text


async def test_validation_redacts_a_key_that_an_upstream_message_contains(
    monkeypatch,
):
    async def echoing_discovery(provider, *, api_key, timeout):
        return pc.ModelDiscoveryResult(
            ok=False,
            provider=provider,
            error=f"provider rejected {api_key}",
            error_kind="http",
            status_code=401,
        )

    monkeypatch.setattr(provider_credentials, "discover_provider_models", echoing_discovery)

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.kind == "invalid_key"
    assert KEY not in outcome.message
    assert KEY not in json.dumps(outcome.to_public_dict())
    assert KEY not in repr(outcome)


def test_redact_secret_replaces_every_occurrence():
    text = f"first {KEY} second {KEY}"

    redacted = provider_credentials.redact_secret(text, KEY)

    assert KEY not in redacted
    assert redacted.count(provider_credentials.REDACTED) == 2
    assert provider_credentials.redact_secret(text, "") == text


async def test_provider_exception_cannot_leak_the_key_through_a_traceback():
    class _HostileProvider(_MemorySecretProvider):
        async def set(self, key: str, value: str, scope: SecretScope) -> None:
            raise RuntimeError(f"provider rejected value {value}")

    with pytest.raises(provider_credentials.ProviderCredentialError) as excinfo:
        await provider_credentials.store_provider_api_key(
            ORG, "openai", KEY, secret_provider=_HostileProvider()
        )

    rendered = "".join(traceback.format_exception(excinfo.value))
    assert KEY not in str(excinfo.value)
    assert KEY not in rendered
    assert excinfo.value.__cause__ is None


async def test_validation_is_total_when_discovery_raises(monkeypatch):
    async def exploding_discovery(provider, *, api_key, timeout):
        raise RuntimeError(f"exploded with {api_key}")

    monkeypatch.setattr(provider_credentials, "discover_provider_models", exploding_discovery)

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.ok is False
    assert outcome.kind == "provider_error"
    assert KEY not in outcome.message


# ── Validation: typed failures from a cheap authenticated call ────────────


async def test_valid_key_reports_models(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        return httpx.Response(200, json={"data": [{"id": "gpt-4o"}, {"id": "o3"}]})

    _install_dispatch(monkeypatch, handler)

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.ok is True
    assert outcome.kind == "valid"
    assert outcome.model_count == 2
    assert KEY not in outcome.message


async def test_rejected_key_is_invalid_key_not_provider_error(monkeypatch):
    _install_dispatch(monkeypatch, lambda request: httpx.Response(401, json={"error": "nope"}))

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.ok is False
    assert outcome.kind == "invalid_key"
    assert "401" in outcome.message
    assert KEY not in outcome.message


async def test_forbidden_key_is_invalid_key(monkeypatch):
    _install_dispatch(monkeypatch, lambda request: httpx.Response(403, json={"error": "forbidden"}))

    outcome = await provider_credentials.validate_provider_api_key("anthropic", KEY)

    assert outcome.kind == "invalid_key"


async def test_unreachable_network_is_its_own_kind(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _install_dispatch(monkeypatch, handler)

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.ok is False
    assert outcome.kind == "network_unreachable"
    assert KEY not in outcome.message


async def test_timeout_is_reported_separately(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    _install_dispatch(monkeypatch, handler)

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.kind == "timeout"


async def test_server_fault_is_a_provider_error(monkeypatch):
    _install_dispatch(monkeypatch, lambda request: httpx.Response(500, text="upstream exploded"))

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert outcome.ok is False
    assert outcome.kind == "provider_error"
    assert "500" in outcome.message
    assert "upstream exploded" not in outcome.message
    assert KEY not in outcome.message


async def test_unsupported_provider_makes_no_network_call(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    _install_dispatch(monkeypatch, handler)

    outcome = await provider_credentials.validate_provider_api_key("copilot", KEY)

    assert outcome.ok is False
    assert outcome.kind == "unsupported"
    assert seen == []


async def test_empty_candidate_key_is_missing_key_without_a_request(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    _install_dispatch(monkeypatch, handler)

    outcome = await provider_credentials.validate_provider_api_key("openai", "  ")

    assert outcome.kind == "missing_key"
    assert seen == []


async def test_validation_never_returns_the_key_in_any_projection(monkeypatch):
    _install_dispatch(
        monkeypatch, lambda request: httpx.Response(200, json={"data": [{"id": "m"}]})
    )

    outcome = await provider_credentials.validate_provider_api_key("openai", KEY)

    assert KEY not in json.dumps(outcome.to_public_dict())
    assert KEY not in repr(outcome)
    assert KEY not in json.dumps(dataclasses.asdict(outcome))
