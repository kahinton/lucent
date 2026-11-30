"""Provider catalog, availability probes, and model discovery for onboarding.

This module is the single place that answers, for every provider Lucent can
reach:

* its stable id and display label,
* what it needs to authenticate (nothing, a coding-engine login, or an API key),
* how its models are discovered and how its availability is probed.

The provider *set* is derived from the existing registries — the LangChain
provider catalog (:mod:`lucent.llm.langchain_providers`), the local-provider
registry (:mod:`lucent.llm.local_providers`), the engine registry
(:mod:`lucent.llm.engine_registry`), and the provider credential definitions in
:mod:`lucent.model_discovery` — so a provider added to any of them appears here
without an edit. No provider list is duplicated in this module.

Two rules are deliberate:

* **Availability is probed, never assumed.** A provider with no configured
  credential is reported as unconfigured, and a local endpoint that does not
  answer is reported as unavailable. Nothing defaults to "available".
* **Capability detection is metadata-only.** Discovery reads model-list
  endpoints (``/api/tags`` for Ollama, ``/v1/models`` for OpenAI-compatible
  vendors, the vendor catalogs for Anthropic and Google). It never issues a chat
  completion to work out what a model can do.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from lucent.llm.engine_registry import (
    ENGINE_REGISTRY,
    compatible_engine_names,
    engine_availability,
    provider_group,
    provider_label,
)
from lucent.llm.langchain_providers import (
    CUSTOM_PROVIDER,
    LANGCHAIN_PROVIDERS,
    normalize_provider,
    provider_package_installed,
)
from lucent.llm.local_providers import (
    LOCAL_PROVIDERS,
    is_local_provider,
    resolve_local_base_url,
)

__all__ = [
    "AuthKind",
    "AvailabilityKind",
    "DiscoveredModelOption",
    "DiscoveryErrorKind",
    "DiscoveryKind",
    "EndpointAvailability",
    "ModelDiscoveryResult",
    "OllamaAvailability",
    "OllamaStatus",
    "ProviderAvailability",
    "ProviderEntry",
    "DEFAULT_DISCOVERY_TIMEOUT",
    "DEFAULT_PROBE_TIMEOUT",
    "discover_anthropic_models",
    "discover_google_models",
    "discover_ollama_models",
    "discover_openai_compatible_models",
    "discover_openai_models",
    "discover_provider_models",
    "probe_http_endpoint",
    "probe_ollama_availability",
    "probe_provider_availability",
    "provider_entries",
    "provider_entry",
    "resolve_ollama_base_url",
]

AuthKind = Literal["none", "oauth", "api_key"]

DiscoveryKind = Literal[
    "ollama_tags",
    "openai_models",
    "anthropic_models",
    "google_models",
    "openai_compatible",
    "engine_catalog",
    "none",
]

AvailabilityKind = Literal["ollama_http", "http", "credential", "engine"]

DiscoveryErrorKind = Literal[
    "unsupported",
    "no_credential",
    "config",
    "network",
    "http",
    "timeout",
    "malformed",
    "unexpected",
]

#: Availability checks must be short: an onboarding page may probe every
#: provider at once, and a hung local server must not hold the request open.
DEFAULT_PROBE_TIMEOUT = 1.5

#: Discovery may legitimately take longer than a liveness check, but it is still
#: bounded so a provider that accepts a connection and then stalls cannot hang
#: the caller.
DEFAULT_DISCOVERY_TIMEOUT = 10.0


# ── Catalog ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ProviderEntry:
    """One provider the codebase can reach, described from the registries.

    ``auth_kind`` describes the credential a *provider* needs, not what an
    individual engine backend may additionally carry: local endpoints and
    ``custom`` report ``none`` because their optional key lives on the backend
    row, while the coding engines report ``oauth`` for their GitHub/ChatGPT
    login.
    """

    id: str
    label: str
    auth_kind: AuthKind
    group: str
    discovery_kind: DiscoveryKind
    availability_kind: AvailabilityKind
    engines: tuple[str, ...] = ()
    credential_secret_key: str | None = None
    credential_env_vars: tuple[str, ...] = ()
    package: str | None = None
    installed: bool = True


# The discovery mechanism each provider *family* uses. This mirrors the
# dispatch in :meth:`lucent.model_discovery.ModelDiscoveryService._discover_provider`
# and is the only place this module names a discovery adapter; the provider list
# itself is derived.
_DISCOVERY_KINDS: dict[str, DiscoveryKind] = {
    "ollama": "ollama_tags",
    "openai": "openai_models",
    "anthropic": "anthropic_models",
    "google": "google_models",
    CUSTOM_PROVIDER: "openai_compatible",
}


def _engine_catalog_providers() -> frozenset[str]:
    """Providers whose catalog is enumerated by a coding engine's own hook.

    Derived from the engine registry (``copilot`` and ``codex`` today): an
    engine that advertises a ``discover`` callable owns a provider catalog.
    """
    return frozenset(
        name
        for name, spec in ENGINE_REGISTRY.items()
        if spec.implemented and spec.discover is not None
    )


def _provider_ids() -> list[str]:
    """Every provider id the codebase describes, in a stable order."""
    ids: list[str] = list(LANGCHAIN_PROVIDERS)
    for name in LOCAL_PROVIDERS:
        if name not in ids:
            ids.append(name)
    for name, spec in ENGINE_REGISTRY.items():
        if not spec.implemented or spec.discover is None:
            continue
        if name not in ids:
            ids.append(name)
    return ids


def _credential_info(provider: str) -> tuple[str | None, tuple[str, ...]]:
    """The canonical provider credential key and env fallbacks, if any."""
    try:
        from lucent.model_discovery import model_provider_credential_definition

        definition = model_provider_credential_definition(provider)
    except Exception:  # noqa: BLE001 — a catalog must still build if secrets are absent
        definition = None
    if definition is None:
        return None, ()
    return definition.secret_key, tuple(definition.env_vars)


def _auth_kind(provider: str, *, credential_key: str | None) -> AuthKind:
    if provider in _engine_catalog_providers():
        # Coding engines authenticate through their own login: the Copilot SDK
        # uses a GitHub token, the Codex SDK a ChatGPT/OpenAI sign-in. Those are
        # OAuth-style flows, not a provider API key entered by the operator.
        return "oauth"
    if credential_key is not None:
        return "api_key"
    spec = LANGCHAIN_PROVIDERS.get(provider)
    if spec is not None and spec.api_key_env:
        return "api_key"
    return "none"


def _availability_kind(provider: str) -> AvailabilityKind:
    if provider == "ollama":
        return "ollama_http"
    if provider in _engine_catalog_providers():
        return "engine"
    if provider == CUSTOM_PROVIDER or is_local_provider(provider):
        return "http"
    return "credential"


def _discovery_kind(provider: str) -> DiscoveryKind:
    configured = _DISCOVERY_KINDS.get(provider)
    if configured is not None:
        return configured
    if provider in _engine_catalog_providers():
        return "engine_catalog"
    return "none"


def _build_entry(provider: str) -> ProviderEntry:
    spec = LANGCHAIN_PROVIDERS.get(provider)
    credential_key, env_vars = _credential_info(provider)
    return ProviderEntry(
        id=provider,
        label=provider_label(provider),
        auth_kind=_auth_kind(provider, credential_key=credential_key),
        group=provider_group(provider),
        discovery_kind=_discovery_kind(provider),
        availability_kind=_availability_kind(provider),
        engines=tuple(compatible_engine_names(provider)),
        credential_secret_key=credential_key,
        credential_env_vars=env_vars,
        package=spec.package if spec is not None else None,
        installed=provider_package_installed(provider) if spec is not None else True,
    )


def provider_entries(*, require_engine: bool = False) -> tuple[ProviderEntry, ...]:
    """Describe every provider the codebase knows about.

    ``require_engine=True`` drops providers that no implemented engine can serve
    in this runtime — the set a wizard may safely offer. The default returns the
    full declared catalog, including providers whose integration package is not
    installed, so callers can show what is missing rather than silently omitting
    it.
    """
    entries = tuple(_build_entry(provider) for provider in _provider_ids())
    if require_engine:
        entries = tuple(entry for entry in entries if entry.engines)
    return entries


def provider_entry(provider: str) -> ProviderEntry | None:
    """The catalog entry for a provider id or alias, or ``None`` if unknown."""
    canonical = normalize_provider(provider)
    if canonical == "github":
        # Historical provider name from before the Copilot engine existed; the
        # discovery dispatch normalizes it the same way. The LangChain alias table
        # cannot carry it because ``copilot`` is an engine-catalog provider, not a
        # LangChain catalog entry.
        canonical = "copilot"
    for entry in provider_entries():
        if entry.id == canonical:
            return entry
    return None


# ── Availability ───────────────────────────────────────────────────────────


OllamaStatus = Literal["reachable", "not_running", "not_installed"]


@dataclass(frozen=True, slots=True)
class OllamaAvailability:
    """Result of probing a local Ollama endpoint.

    ``not_installed`` and ``not_running`` are kept distinct on purpose: the
    first means no endpoint is configured and nothing answers on the
    conventional local port, while the second means an endpoint *was* configured
    but refused or timed out. A container cannot inspect the host's binaries, so
    this is the honest boundary of what an HTTP probe can tell.
    """

    status: OllamaStatus
    available: bool
    base_url: str
    version: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class EndpointAvailability:
    """Reachability of a self-hosted, OpenAI-compatible endpoint."""

    available: bool
    status: Literal["reachable", "not_running", "unconfigured"]
    base_url: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ProviderAvailability:
    """Provider-agnostic availability verdict for one catalog entry."""

    provider: str
    kind: AvailabilityKind
    available: bool
    status: str
    detail: str = ""
    version: str | None = None


def resolve_ollama_base_url(base_url: str | None = None) -> tuple[str, bool]:
    """Resolve the Ollama base URL and whether it was explicitly configured.

    Order: explicit argument → ``OLLAMA_HOST`` → the local-provider registry's
    default. The boolean is what lets the probe tell "nothing configured and
    nothing listening" (not installed) from "configured but down" (not running).
    """
    explicit = (base_url or os.environ.get("OLLAMA_HOST") or "").strip()
    if explicit:
        return explicit.rstrip("/"), True
    spec = LOCAL_PROVIDERS["ollama"]
    return spec.default_base_url.rstrip("/"), False


def _ollama_api_base(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base if base.endswith("/api") else f"{base}/api"


def _probe_ollama_unavailable(resolved: str, explicit: bool, detail: str) -> OllamaAvailability:
    status: OllamaStatus = "not_running" if explicit else "not_installed"
    return OllamaAvailability(status, False, resolved, None, detail)


async def probe_ollama_availability(
    base_url: str | None = None,
    *,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
) -> OllamaAvailability:
    """Check a local Ollama endpoint, returning a version when it reports one.

    Never raises and never outlives ``timeout``: the HTTP call is bounded both by
    httpx's own timeout and by an ``asyncio.wait_for`` hard stop, so a server
    that accepts a connection and then stalls cannot hold the caller.
    """
    resolved, explicit = resolve_ollama_base_url(base_url)
    api_base = _ollama_api_base(resolved)

    try:
        payload = await _get_json(f"{api_base}/version", timeout=timeout)
        version = None
        if isinstance(payload, dict):
            raw = payload.get("version")
            if isinstance(raw, str) and raw.strip():
                version = raw.strip()[:100]
        return OllamaAvailability("reachable", True, resolved, version, "Ollama responded.")
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code != 404:
            # Any HTTP answer proves something is listening; a 4xx/5xx from an
            # unauthenticated version endpoint is not "not running".
            return OllamaAvailability(
                "reachable",
                True,
                resolved,
                None,
                f"Ollama responded with HTTP {status_code}.",
            )
        # Ollama before 0.1.30 has no /api/version; /api/tags still proves life.
        try:
            await _get_json(f"{api_base}/tags", timeout=timeout)
        except (TimeoutError, httpx.TimeoutException):
            return _probe_ollama_unavailable(
                resolved,
                explicit,
                "Ollama's version endpoint answered but the model list timed out.",
            )
        except httpx.RequestError as exc:
            return _probe_ollama_unavailable(
                resolved,
                explicit,
                "Ollama's version endpoint answered but the model list "
                f"failed ({type(exc).__name__}).",
            )
        except httpx.HTTPStatusError as tags_exc:
            return OllamaAvailability(
                "reachable",
                True,
                resolved,
                None,
                f"Ollama responded with HTTP {tags_exc.response.status_code}.",
            )
        except ValueError:
            return OllamaAvailability(
                "reachable",
                True,
                resolved,
                None,
                "Ollama is reachable but the model-list payload was not JSON.",
            )
        return OllamaAvailability(
            "reachable",
            True,
            resolved,
            None,
            "Ollama is reachable but does not report a version.",
        )
    except ValueError:
        # A response arrived but was not JSON — the server is up.
        return OllamaAvailability(
            "reachable",
            True,
            resolved,
            None,
            "Ollama responded, but the version payload was not JSON.",
        )
    except (TimeoutError, httpx.TimeoutException):
        return _probe_ollama_unavailable(
            resolved, explicit, f"No response from Ollama within {timeout:g}s."
        )
    except httpx.RequestError as exc:
        return _probe_ollama_unavailable(
            resolved, explicit, f"Ollama could not be reached ({type(exc).__name__})."
        )
    except Exception as exc:  # noqa: BLE001 — a liveness probe is total by contract
        return _probe_ollama_unavailable(
            resolved, explicit, f"Ollama probe failed ({type(exc).__name__})."
        )


async def probe_http_endpoint(
    base_url: str, *, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> EndpointAvailability:
    """Check that a self-hosted OpenAI-compatible endpoint answers at all."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return EndpointAvailability(False, "unconfigured", "", "No endpoint configured.")
    url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
    try:
        await _get_json(url, timeout=timeout)
        return EndpointAvailability(True, "reachable", base, "Endpoint responded.")
    except httpx.HTTPStatusError as exc:
        # An auth rejection still means the endpoint is running.
        return EndpointAvailability(
            True, "reachable", base, f"Endpoint responded with HTTP {exc.response.status_code}."
        )
    except ValueError:
        return EndpointAvailability(
            True, "reachable", base, "Endpoint responded, but not with JSON."
        )
    except (TimeoutError, httpx.TimeoutException):
        return EndpointAvailability(False, "not_running", base, f"No response within {timeout:g}s.")
    except httpx.RequestError as exc:
        return EndpointAvailability(
            False, "not_running", base, f"Endpoint could not be reached ({type(exc).__name__})."
        )
    except Exception as exc:  # noqa: BLE001 — a liveness probe is total by contract
        return EndpointAvailability(
            False, "not_running", base, f"Endpoint probe failed ({type(exc).__name__})."
        )


async def probe_provider_availability(
    entry: ProviderEntry,
    *,
    base_url: str | None = None,
    credential_present: bool | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
) -> ProviderAvailability:
    """Probe one catalog entry using the mechanism its entry declares.

    ``credential_present`` is required for API-key providers: this module has no
    database access, and availability must never be assumed. Pass ``None`` and
    the verdict is an honest "unknown".
    """
    if entry.availability_kind == "ollama_http":
        result = await probe_ollama_availability(base_url, timeout=timeout)
        return ProviderAvailability(
            entry.id,
            entry.availability_kind,
            result.available,
            result.status,
            result.detail,
            result.version,
        )
    if entry.availability_kind == "http":
        endpoint = base_url
        if not endpoint and is_local_provider(entry.id):
            endpoint = resolve_local_base_url(LOCAL_PROVIDERS[entry.id])
        result = await probe_http_endpoint(endpoint or "", timeout=timeout)
        return ProviderAvailability(
            entry.id,
            entry.availability_kind,
            result.available,
            result.status,
            result.detail,
        )
    if entry.availability_kind == "engine":
        availability = engine_availability(entry.id)
        return ProviderAvailability(
            entry.id,
            entry.availability_kind,
            availability.available,
            "available" if availability.available else "unavailable",
            availability.detail,
        )
    if credential_present is None:
        return ProviderAvailability(
            entry.id,
            entry.availability_kind,
            False,
            "unknown",
            "No credential information supplied; availability not assumed.",
        )
    return ProviderAvailability(
        entry.id,
        entry.availability_kind,
        credential_present,
        "configured" if credential_present else "not_configured",
        "" if credential_present else "No credential is configured for this provider.",
    )


# ── Model discovery ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DiscoveredModelOption:
    """A normalized model option, safe to hand to a picker."""

    id: str
    label: str
    context_window: int | None = None


@dataclass(frozen=True, slots=True)
class ModelDiscoveryResult:
    """Outcome of one discovery call — a result, never a raised exception."""

    ok: bool
    provider: str
    models: tuple[DiscoveredModelOption, ...] = ()
    error: str | None = None
    error_kind: DiscoveryErrorKind | None = None
    #: HTTP status of the failed model-list call, when one was received. Lets a
    #: caller tell a rejected credential (401/403) from a provider fault (5xx)
    #: without parsing the human-readable error text.
    status_code: int | None = None


def _failure(
    provider: str,
    kind: DiscoveryErrorKind,
    message: str,
    *,
    status_code: int | None = None,
) -> ModelDiscoveryResult:
    return ModelDiscoveryResult(False, provider, (), message, kind, status_code)


def _success(provider: str, models: list[DiscoveredModelOption]) -> ModelDiscoveryResult:
    return ModelDiscoveryResult(True, provider, tuple(models))


def _humanize(model_id: str) -> str:
    cleaned = (model_id or "").strip()
    if cleaned.startswith("models/"):
        cleaned = cleaned.split("/", 1)[1]
    if cleaned.lower().endswith(".gguf"):
        cleaned = cleaned[: -len(".gguf")]
    return re.sub(r"[-_:]+", " ", cleaned).strip().title() or (model_id or "")


def _optional_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _model_list(payload: Any, key: str) -> list[Any] | None:
    """Return the model array from a catalog payload, or ``None`` if malformed."""
    if not isinstance(payload, dict):
        return None
    rows = payload.get(key)
    if not isinstance(rows, list):
        return None
    return rows


async def _get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float,
) -> Any:
    """GET and decode JSON under two independent hard timeouts.

    The client carries httpx's timeout so the socket layer gives up, and
    ``asyncio.wait_for`` caps the whole exchange even if a transport ignores it.
    """
    async with _make_client(timeout) as client:
        response = await asyncio.wait_for(
            client.get(url, headers=headers, params=params), timeout=timeout
        )
    response.raise_for_status()
    return response.json()


def _make_client(timeout: float) -> httpx.AsyncClient:
    """Build the HTTP client. Tests swap the transport via this seam."""
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=timeout))


async def _request_json(
    provider: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float,
) -> tuple[Any, ModelDiscoveryResult | None]:
    """Run a request, translating failures into a typed result.

    Error text never contains the URL or headers: Google's key is a query
    parameter, so echoing a request would leak it.
    """
    try:
        return await _get_json(url, headers=headers, params=params, timeout=timeout), None
    except httpx.HTTPStatusError as exc:
        return None, _failure(
            provider,
            "http",
            f"{provider} model list returned HTTP {exc.response.status_code}.",
            status_code=exc.response.status_code,
        )
    except (TimeoutError, httpx.TimeoutException):
        return None, _failure(provider, "timeout", f"{provider} model list timed out.")
    except httpx.RequestError as exc:
        return None, _failure(
            provider,
            "network",
            f"{provider} model list could not be reached ({type(exc).__name__}).",
        )
    except ValueError:
        return None, _failure(provider, "malformed", f"{provider} returned a non-JSON model list.")
    except Exception as exc:  # noqa: BLE001 — discovery is total by contract
        return None, _failure(
            provider, "unexpected", f"{provider} discovery failed ({type(exc).__name__})."
        )


def _openai_compatible_models_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/models"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    if base.endswith("/v1"):
        return f"{base}/models"
    return f"{base}/v1/models"


async def discover_ollama_models(
    base_url: str | None = None,
    *,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    """List locally pulled Ollama models via ``/api/tags``.

    The context hint comes from ``details.context_length`` when the tags row
    carries it; the more precise ``/api/show`` value is deliberately not fetched
    here because it costs one request per model.
    """
    resolved, _ = resolve_ollama_base_url(base_url)
    payload, failure = await _request_json(
        "ollama", f"{_ollama_api_base(resolved)}/tags", timeout=timeout
    )
    if failure is not None:
        return failure
    rows = _model_list(payload, "models")
    if rows is None:
        return _failure("ollama", "malformed", "Ollama returned an unexpected /api/tags payload.")
    models: list[DiscoveredModelOption] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("model") or row.get("name") or "").strip()
        if not model_id:
            continue
        details = row.get("details") or {}
        context = (
            _optional_int(details.get("context_length")) if isinstance(details, dict) else None
        )
        models.append(
            DiscoveredModelOption(
                id=model_id,
                label=str(row.get("name") or _humanize(model_id)),
                context_window=context,
            )
        )
    return _success("ollama", models)


async def _discover_openai_style(
    provider: str,
    base_url: str,
    *,
    timeout: float,
    key_header: dict[str, str],
) -> ModelDiscoveryResult:
    payload, failure = await _request_json(
        provider,
        _openai_compatible_models_url(base_url),
        headers=key_header,
        timeout=timeout,
    )
    if failure is not None:
        return failure
    rows = _model_list(payload, "data")
    if rows is None:
        # A few OSS servers use ``models`` instead of OpenAI's ``data``.
        rows = _model_list(payload, "models")
    if rows is None:
        return _failure(
            provider, "malformed", f"{provider} returned an unexpected model-list payload."
        )
    models: list[DiscoveredModelOption] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("id") or row.get("model") or row.get("name") or "").strip()
        if not model_id:
            continue
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        models.append(
            DiscoveredModelOption(
                id=model_id,
                label=str(row.get("name") or row.get("display_name") or _humanize(model_id)),
                context_window=_optional_int(
                    row.get("context_length")
                    or row.get("context_window")
                    or row.get("max_model_len")
                    or (meta or {}).get("n_ctx_train")
                ),
            )
        )
    return _success(provider, models)


async def discover_openai_models(
    api_key: str,
    *,
    base_url: str | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    """List OpenAI (or OPENAI_BASE_URL-compatible) models via ``/v1/models``."""
    if not (api_key or "").strip():
        return _failure("openai", "no_credential", "No OpenAI API key is configured.")
    base = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com").strip()
    return await _discover_openai_style(
        "openai",
        base,
        timeout=timeout,
        key_header={"Authorization": f"Bearer {api_key.strip()}"},
    )


async def discover_openai_compatible_models(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    """List models from a self-hosted OpenAI-compatible endpoint."""
    if not (base_url or "").strip():
        return _failure(
            CUSTOM_PROVIDER,
            "config",
            "No endpoint base URL is configured for this OpenAI-compatible provider.",
        )
    key = (api_key or "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    return await _discover_openai_style(
        CUSTOM_PROVIDER,
        base_url.strip(),
        timeout=timeout,
        key_header=headers or {},
    )


async def discover_anthropic_models(
    api_key: str,
    *,
    base_url: str | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    """List Anthropic models via its ``/v1/models`` catalog."""
    if not (api_key or "").strip():
        return _failure("anthropic", "no_credential", "No Anthropic API key is configured.")
    base = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
    payload, failure = await _request_json(
        "anthropic",
        url,
        headers={
            "x-api-key": api_key.strip(),
            "anthropic-version": "2023-06-01",
        },
        timeout=timeout,
    )
    if failure is not None:
        return failure
    rows = _model_list(payload, "data")
    if rows is None:
        return _failure(
            "anthropic", "malformed", "Anthropic returned an unexpected model-list payload."
        )
    models: list[DiscoveredModelOption] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("id") or "").strip()
        if not model_id:
            continue
        models.append(
            DiscoveredModelOption(
                id=model_id,
                label=str(row.get("display_name") or _humanize(model_id)),
                context_window=_optional_int(row.get("max_input_tokens")),
            )
        )
    return _success("anthropic", models)


async def discover_google_models(
    api_key: str,
    *,
    base_url: str | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    """List Gemini models that support ``generateContent``."""
    if not (api_key or "").strip():
        return _failure("google", "no_credential", "No Google Gemini API key is configured.")
    base = (base_url or "https://generativelanguage.googleapis.com/v1beta/models").strip()
    url = base if base.rstrip("/").endswith("/models") else f"{base.rstrip('/')}/models"
    payload, failure = await _request_json(
        "google",
        url,
        # The key travels in the query string; the error translator never echoes
        # the URL, so it cannot leak here.
        params={"key": api_key.strip(), "pageSize": 1000},
        timeout=timeout,
    )
    if failure is not None:
        return failure
    rows = _model_list(payload, "models")
    if rows is None:
        return _failure("google", "malformed", "Google returned an unexpected model-list payload.")
    models: list[DiscoveredModelOption] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        methods = row.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        raw_id = str(row.get("baseModelId") or row.get("name") or "").strip()
        model_id = raw_id.split("/", 1)[1] if raw_id.startswith("models/") else raw_id
        if not model_id:
            continue
        models.append(
            DiscoveredModelOption(
                id=model_id,
                label=str(row.get("displayName") or _humanize(model_id)),
                context_window=_optional_int(row.get("inputTokenLimit")),
            )
        )
    return _success("google", models)


async def discover_provider_models(
    provider: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    """Dispatch discovery to the adapter the provider's catalog entry names.

    Always returns a :class:`ModelDiscoveryResult`; an unsupported provider, a
    missing credential, a dead network, a bad HTTP status, a timeout, and a
    malformed payload are all reported as failures rather than raised.
    """
    canonical = normalize_provider(provider)
    if canonical == "ollama":
        return await discover_ollama_models(base_url, timeout=timeout)
    if canonical == "openai":
        return await discover_openai_models(api_key or "", base_url=base_url, timeout=timeout)
    if canonical == "anthropic":
        return await discover_anthropic_models(api_key or "", base_url=base_url, timeout=timeout)
    if canonical == "google":
        return await discover_google_models(api_key or "", base_url=base_url, timeout=timeout)
    if canonical == CUSTOM_PROVIDER:
        return await discover_openai_compatible_models(
            base_url or "", api_key=api_key, timeout=timeout
        )
    entry = provider_entry(canonical)
    if entry is not None and entry.discovery_kind == "engine_catalog":
        return _failure(
            canonical,
            "unsupported",
            f"{entry.label} models are listed by its coding engine, not an HTTP catalog.",
        )
    if entry is not None and entry.discovery_kind == "none":
        return _failure(
            canonical,
            "unsupported",
            f"No model-list adapter is implemented for {entry.label}.",
        )
    return _failure(canonical, "unsupported", f"Unknown model provider: {provider!r}.")
