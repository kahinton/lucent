"""Tests for the provider catalog, availability probes, and model discovery."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from lucent.llm import provider_catalog as pc


@pytest.fixture
def install_transport(monkeypatch):
    """Route the module's HTTP client through a recording ``MockTransport``."""

    def install(handler):
        seen: list[httpx.Request] = []

        async def record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            result = handler(request)
            if asyncio.iscoroutine(result):
                result = await result
            return result

        transport = httpx.MockTransport(record)
        monkeypatch.setattr(
            pc,
            "_make_client",
            lambda timeout: httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(timeout)),
        )
        return seen

    return install


# ── Catalog ────────────────────────────────────────────────────────────────


def test_catalog_is_derived_from_the_existing_registries():
    from lucent.llm.engine_registry import provider_group, provider_label
    from lucent.llm.langchain_providers import LANGCHAIN_PROVIDERS
    from lucent.llm.local_providers import LOCAL_PROVIDERS

    entries = {entry.id: entry for entry in pc.provider_entries()}

    assert set(LANGCHAIN_PROVIDERS) <= set(entries)
    assert set(LOCAL_PROVIDERS) <= set(entries)
    # Engine-catalog providers are derived from the engine registry.
    assert {"copilot", "codex"} <= set(entries)

    for provider in ("ollama", "openai", "anthropic", "google", "custom"):
        assert entries[provider].label == provider_label(provider)
        assert entries[provider].group == provider_group(provider)


def test_entries_declare_auth_discovery_and_availability():
    entries = {entry.id: entry for entry in pc.provider_entries()}

    assert entries["ollama"].auth_kind == "none"
    assert entries["ollama"].discovery_kind == "ollama_tags"
    assert entries["ollama"].availability_kind == "ollama_http"

    assert entries["openai"].auth_kind == "api_key"
    assert entries["openai"].discovery_kind == "openai_models"
    assert entries["openai"].availability_kind == "credential"
    assert entries["openai"].credential_secret_key == "model_providers.openai.api_key"

    assert entries["anthropic"].discovery_kind == "anthropic_models"
    assert entries["google"].discovery_kind == "google_models"
    assert entries["custom"].discovery_kind == "openai_compatible"

    assert entries["copilot"].auth_kind == "oauth"
    assert entries["copilot"].discovery_kind == "engine_catalog"
    assert entries["codex"].auth_kind == "oauth"
    assert entries["codex"].discovery_kind == "engine_catalog"


def test_provider_entry_resolves_aliases_and_unknown_ids():
    assert pc.provider_entry("gemini").id == "google"
    assert pc.provider_entry("github").id == "copilot"
    assert pc.provider_entry("no-such-provider") is None


# ── Ollama availability ────────────────────────────────────────────────────


async def test_ollama_probe_reports_reachable_with_version(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/version"
        return httpx.Response(200, json={"version": "0.5.7"})

    install_transport(handler)

    result = await pc.probe_ollama_availability("http://ollama.test:11434")

    assert result.status == "reachable"
    assert result.available is True
    assert result.version == "0.5.7"


async def test_ollama_probe_honours_the_hard_timeout(install_transport):
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"version": "9.9.9"})

    install_transport(slow)

    started = time.monotonic()
    result = await pc.probe_ollama_availability("http://ollama.test", timeout=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"probe stalled for {elapsed:.2f}s"
    assert result.status == "not_running"
    assert result.available is False
    assert result.version is None


async def test_ollama_probe_unreachable_explicit_host_is_not_running(
    install_transport, monkeypatch
):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    install_transport(handler)

    result = await pc.probe_ollama_availability("http://ollama.test")

    assert result.status == "not_running"
    assert result.available is False


async def test_ollama_probe_unconfigured_and_unreachable_is_not_installed(
    install_transport, monkeypatch
):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    install_transport(handler)

    result = await pc.probe_ollama_availability()

    assert result.status == "not_installed"
    assert result.available is False
    # The conventional local endpoint is what was probed.
    assert result.base_url == "http://localhost:11434"


async def test_ollama_probe_falls_back_to_tags_without_a_version(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(404, json={"error": "not found"})
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": []})

    install_transport(handler)

    result = await pc.probe_ollama_availability("http://ollama.test")

    assert result.status == "reachable"
    assert result.available is True
    assert result.version is None


async def test_provider_availability_is_never_assumed(install_transport):
    entry = pc.provider_entry("openai")

    unknown = await pc.probe_provider_availability(entry)
    assert unknown.status == "unknown"
    assert unknown.available is False

    configured = await pc.probe_provider_availability(entry, credential_present=True)
    assert configured.status == "configured"
    assert configured.available is True


# ── Model discovery ────────────────────────────────────────────────────────


async def test_discover_ollama_models_normalizes_entries(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        assert request.url.host == "ollama.test"
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "llama3.2:3b",
                        "model": "llama3.2:3b",
                        "details": {"context_length": 131072},
                    },
                    {"name": "", "model": ""},
                ]
            },
        )

    install_transport(handler)

    result = await pc.discover_ollama_models("http://ollama.test")

    assert result.ok is True
    assert result.error is None
    assert [m.id for m in result.models] == ["llama3.2:3b"]
    assert result.models[0].context_window == 131072


async def test_discover_ollama_empty_model_list_is_a_success(install_transport):
    install_transport(lambda request: httpx.Response(200, json={"models": []}))

    result = await pc.discover_ollama_models("http://ollama.test")

    assert result.ok is True
    assert result.models == ()
    assert result.error is None


async def test_discover_malformed_provider_response_is_reported(install_transport):
    install_transport(lambda request: httpx.Response(200, json={"models": "not-a-list"}))

    result = await pc.discover_ollama_models("http://ollama.test")

    assert result.ok is False
    assert result.error_kind == "malformed"
    assert result.models == ()


async def test_discover_non_json_response_is_reported_as_malformed(install_transport):
    install_transport(lambda request: httpx.Response(200, content=b"<html>not json</html>"))

    result = await pc.discover_ollama_models("http://ollama.test")

    assert result.ok is False
    assert result.error_kind == "malformed"


async def test_discover_unreachable_host_is_reported_not_raised(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    install_transport(handler)

    result = await pc.discover_ollama_models("http://ollama.test")

    assert result.ok is False
    assert result.error_kind == "network"
    assert result.models == ()


async def test_discover_openai_models_requires_a_key_before_any_request(
    install_transport,
):
    seen = install_transport(lambda request: httpx.Response(200, json={"data": []}))

    result = await pc.discover_openai_models("")

    assert result.ok is False
    assert result.error_kind == "no_credential"
    assert seen == []


async def test_discover_openai_models_parses_and_sends_the_key(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["authorization"] == "Bearer sk-test"
        return httpx.Response(
            200,
            json={"data": [{"id": "gpt-5.4", "owned_by": "openai"}]},
        )

    install_transport(handler)

    result = await pc.discover_openai_models("sk-test", base_url="http://openai.test")

    assert result.ok is True
    assert [m.id for m in result.models] == ["gpt-5.4"]


async def test_discover_anthropic_models_uses_display_names(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "anthropic-test"
        return httpx.Response(
            200,
            json={"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]},
        )

    install_transport(handler)

    result = await pc.discover_anthropic_models("anthropic-test", base_url="http://anthropic.test")

    assert result.ok is True
    assert result.models[0].id == "claude-sonnet-4-5"
    assert result.models[0].label == "Claude Sonnet 4.5"


async def test_discover_google_models_filters_non_generation_models(
    install_transport,
):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["key"] == "google-test"
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "models/gemini-2.5-pro",
                        "baseModelId": "gemini-2.5-pro",
                        "displayName": "Gemini 2.5 Pro",
                        "inputTokenLimit": 1048576,
                        "supportedGenerationMethods": ["generateContent"],
                    },
                    {
                        "name": "models/text-embedding-004",
                        "supportedGenerationMethods": ["embedContent"],
                    },
                ]
            },
        )

    install_transport(handler)

    result = await pc.discover_google_models(
        "google-test", base_url="http://google.test/v1beta/models"
    )

    assert result.ok is True
    assert [m.id for m in result.models] == ["gemini-2.5-pro"]
    assert result.models[0].context_window == 1048576


async def test_dispatch_reports_engine_catalog_providers_without_network():
    result = await pc.discover_provider_models("copilot")

    assert result.ok is False
    assert result.error_kind == "unsupported"


async def test_discover_http_error_is_reported_and_never_echoes_the_key(
    install_transport,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    install_transport(handler)

    result = await pc.discover_google_models(
        "super-secret-google-key", base_url="http://google.test/v1beta/models"
    )

    assert result.ok is False
    assert result.error_kind == "http"
    assert "401" in result.error
    assert "super-secret-google-key" not in result.error


async def test_ollama_probe_404_with_non_json_tags_is_still_reachable(
    install_transport,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, content=b"not json")

    install_transport(handler)

    result = await pc.probe_ollama_availability("http://ollama.test")

    assert result.status == "reachable"
    assert result.available is True


# ── The settled rule: metadata only ────────────────────────────────────────


async def test_discovery_never_issues_a_chat_completion(install_transport):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json={"models": []})
        if "google" in request.url.host:
            return httpx.Response(200, json={"models": []})
        return httpx.Response(200, json={"data": []})

    seen = install_transport(handler)

    await pc.discover_ollama_models("http://ollama.test")
    await pc.discover_openai_models("k", base_url="http://openai.test")
    await pc.discover_anthropic_models("k", base_url="http://anthropic.test")
    await pc.discover_google_models("k", base_url="http://google.test/v1beta/models")
    await pc.discover_openai_compatible_models("http://custom.test")

    assert seen, "discovery made no requests; the guard would be vacuous"
    for request in seen:
        assert request.method == "GET"
        path = request.url.path
        assert "chat" not in path
        assert "/completions" not in path
        assert path.endswith("/models") or path.endswith("/tags")
