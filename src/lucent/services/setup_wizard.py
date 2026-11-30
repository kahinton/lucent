"""Server-side orchestration for the guided provider onboarding wizard.

The wizard is a small, explicit state machine. Every step is a server-side
transition, not a client-side illusion: a request may only advance from the step
that is currently recorded, so a replayed POST, a stale tab, or a hand-crafted
out-of-order request is rejected instead of corrupting the flow. A ``GET`` never
mutates anything beyond creating the initial state, which is what makes refresh
and back-button navigation safe.

Two properties are deliberate:

* **Nothing is written until the last step.** Provider credentials, backends and
  model rows are persisted only by :func:`finish_setup`. An abandoned wizard
  therefore cannot leave a half-written provider behind, and no row at all
  exists until the operator confirms.
* **The state is server-side and per-user.** The browser holds only an opaque
  token; the step, the chosen provider, the candidate key, and the discovered
  models live in this process. Lucent runs a single uvicorn worker (see
  ``lucent.server``), so this is the whole story — there is no second worker to
  diverge from.

The candidate API key lives in memory between the credentials and finish steps
and is excluded from every serialized projection (:meth:`SetupWizardState.
to_public_dict` and ``repr=False``); the only durable copy is written by the
existing secrets service at finish time.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlparse

import asyncpg

from lucent.llm.engine_registry import default_engine_for_provider
from lucent.llm.langchain_providers import CUSTOM_PROVIDER
from lucent.llm.provider_catalog import (
    DEFAULT_DISCOVERY_TIMEOUT,
    DEFAULT_PROBE_TIMEOUT,
    DiscoveredModelOption,
    ModelDiscoveryResult,
    discover_provider_models,
    probe_provider_availability,
    provider_entries,
    provider_entry,
)
from lucent.logging import get_logger
from lucent.services.provider_credentials import (
    ProviderCredentialReference,
    store_provider_api_key,
    validate_provider_api_key,
)

__all__ = [
    "WIZARD_COOKIE_NAME",
    "WIZARD_STEPS",
    "SetupStep",
    "SetupWizardError",
    "SetupWizardState",
    "SetupWizardStore",
    "choose_model",
    "choose_provider",
    "finish_setup",
    "provider_options",
    "require_state",
    "run_discovery",
    "submit_credentials",
    "wizard_payload",
]

logger = get_logger(__name__)

#: The browser-side handle for the server-side state. Opaque and HttpOnly.
WIZARD_COOKIE_NAME = "lucent_setup_wizard"

SetupStep = Literal["provider", "credentials", "discover", "model", "finish", "done"]

#: The ordered flow the UI renders. ``done`` is terminal and not offered.
WIZARD_STEPS: tuple[str, ...] = ("provider", "credentials", "discover", "model", "finish")

_DONE: SetupStep = "done"

#: How long an idle wizard survives. Long enough to find an API key, short
#: enough that an abandoned setup does not pin memory indefinitely.
DEFAULT_WIZARD_TTL_SECONDS = 3600
DEFAULT_MAX_WIZARDS = 1000


class SetupWizardError(Exception):
    """A rejected wizard transition or an invalid choice.

    ``kind`` is the stable code the UI switches on; ``message`` is safe to show
    a person. Neither ever contains key material.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status_code: int = 400,
        step: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status_code = status_code
        self.step = step

    def to_public_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "message": self.message, "step": self.step}


# ── State ──────────────────────────────────────────────────────────────────


@dataclass
class SetupWizardState:
    """One in-flight onboarding flow.

    ``api_key`` is the only secret field: it is held only between the
    credentials and finish steps, excluded from ``repr`` and from
    :meth:`to_public_dict`, and cleared once the flow completes.
    """

    token: str
    user_id: str | None = None
    organization_id: str | None = None
    step: str = "provider"
    provider: str | None = None
    auth_kind: str | None = None
    engine: str | None = None
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    credential_verified: bool | None = None
    credential_notice: str | None = None
    discovered_models: tuple[DiscoveredModelOption, ...] = ()
    discovery_error: str | None = None
    discovery_error_kind: str | None = None
    manual_entry_allowed: bool = False
    selected_model_id: str | None = None
    selected_model_label: str | None = None
    selected_model_context: int | None = None
    result: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)
    # Guards one wizard's transitions; separate wizards never contend.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    def touch(self) -> None:
        self.updated_at = time.monotonic()

    def to_public_dict(self) -> dict[str, Any]:
        """A response-safe projection. Never includes ``api_key``."""
        return {
            "step": self.step,
            "steps": list(WIZARD_STEPS),
            "provider": self.provider,
            "auth_kind": self.auth_kind,
            "engine": self.engine,
            "base_url": self.base_url,
            "credential_verified": self.credential_verified,
            "credential_notice": self.credential_notice,
            "discovered_models": [
                {
                    "id": model.id,
                    "label": model.label,
                    "context_window": model.context_window,
                }
                for model in self.discovered_models
            ],
            "discovery_error": (
                {"kind": self.discovery_error_kind, "message": self.discovery_error}
                if self.discovery_error_kind
                else None
            ),
            "manual_entry_allowed": self.manual_entry_allowed,
            "selected_model": (
                {
                    "id": self.selected_model_id,
                    "label": self.selected_model_label,
                    "context_window": self.selected_model_context,
                }
                if self.selected_model_id
                else None
            ),
            "completed": self.step == _DONE,
            "result": self.result,
        }


class SetupWizardStore:
    """Process-local store of in-flight wizards, keyed by an opaque token.

    Single-uvicorn-worker deployment, so process-local is the whole state. The
    store keeps expired entries out and caps its size, so an abandoned flow
    cannot grow without bound.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_WIZARD_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_WIZARDS,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._states: dict[str, SetupWizardState] = {}
        self._lock = asyncio.Lock()

    async def create(
        self,
        *,
        user_id: str | None,
        organization_id: str | None,
        token: str | None = None,
    ) -> SetupWizardState:
        async with self._lock:
            self._prune_locked()
            if token and token in self._states:
                return self._states[token]
            new_token = token or secrets.token_urlsafe(32)
            state = SetupWizardState(
                token=new_token,
                user_id=str(user_id) if user_id else None,
                organization_id=str(organization_id) if organization_id else None,
            )
            if len(self._states) >= self.max_entries:
                oldest = min(self._states, key=lambda key: self._states[key].updated_at)
                self._states.pop(oldest, None)
            self._states[new_token] = state
            return state

    async def get(self, token: str | None) -> SetupWizardState | None:
        if not token:
            return None
        async with self._lock:
            self._prune_locked()
            return self._states.get(token)

    async def save(self, state: SetupWizardState) -> None:
        """Record a transition. The state object is mutated in place under its
        own lock; this only refreshes the TTL bookkeeping."""
        async with self._lock:
            state.touch()
            self._states[state.token] = state

    async def delete(self, token: str | None) -> None:
        if not token:
            return
        async with self._lock:
            self._states.pop(token, None)

    def _prune_locked(self) -> None:
        cutoff = time.monotonic() - self.ttl_seconds
        expired = [token for token, state in self._states.items() if state.updated_at < cutoff]
        for token in expired:
            self._states.pop(token, None)

    async def clear(self) -> None:
        async with self._lock:
            self._states.clear()


#: The process-wide store. Tests build their own instance for isolation.
wizard_store = SetupWizardStore()

# Seams held as module names so tests can substitute a validator or discoverer
# without a network call. Production always reaches the real adapters.
ValidateKey = Callable[..., Awaitable[Any]]
DiscoverModels = Callable[..., Awaitable[ModelDiscoveryResult]]


async def _validate_key(provider: str, api_key: str, *, timeout: float = DEFAULT_DISCOVERY_TIMEOUT):
    return await validate_provider_api_key(provider, api_key, timeout=timeout)


async def _discover(
    provider: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ModelDiscoveryResult:
    return await discover_provider_models(
        provider, api_key=api_key, base_url=base_url, timeout=timeout
    )


# ── Transition helpers ─────────────────────────────────────────────────────


async def require_state(store: SetupWizardStore, token: str | None) -> SetupWizardState:
    state = await store.get(token)
    if state is None:
        raise SetupWizardError(
            "no_wizard",
            "This setup session has expired. Start the setup flow again.",
            status_code=404,
        )
    return state


def _out_of_order(state: SetupWizardState, expected: str) -> SetupWizardError:
    return SetupWizardError(
        "out_of_order",
        f"This step cannot be submitted from '{state.step}'. Expected '{expected}'.",
        status_code=409,
        step=state.step,
    )


def _entry_for(provider: str | None):
    entry = provider_entry(provider or "")
    if entry is None:
        raise SetupWizardError(
            "unknown_provider",
            f"Unknown provider: {provider!r}.",
            step="provider",
        )
    if not entry.engines:
        raise SetupWizardError(
            "provider_unavailable",
            f"No implemented engine can run {entry.label}.",
            step="provider",
        )
    return entry


def _clean_base_url(raw: str | None, *, required: bool) -> str | None:
    value = (raw or "").strip()
    if not value:
        if required:
            raise SetupWizardError(
                "base_url_required",
                "This provider needs an endpoint base URL.",
                step="provider",
            )
        return None
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SetupWizardError(
            "invalid_base_url",
            "The endpoint must be an absolute http:// or https:// URL.",
            step="provider",
        )
    return value.rstrip("/")


def _reset_downstream(state: SetupWizardState) -> None:
    state.api_key = None
    state.credential_verified = None
    state.credential_notice = None
    state.discovered_models = ()
    state.discovery_error = None
    state.discovery_error_kind = None
    state.manual_entry_allowed = False
    state.selected_model_id = None
    state.selected_model_label = None
    state.selected_model_context = None


# ── Steps ──────────────────────────────────────────────────────────────────


async def choose_provider(
    store: SetupWizardStore,
    token: str,
    provider: str,
    *,
    base_url: str | None = None,
) -> SetupWizardState:
    """Step 1 — record the provider and move to its next applicable step.

    Selecting a provider again (the back-button path) deliberately resets
    everything downstream, so a credential or model chosen for the previous
    provider can never leak into the new one.
    """
    state = await require_state(store, token)
    async with state.lock:
        if state.step == _DONE:
            raise SetupWizardError(
                "out_of_order", "This setup flow is already complete.", status_code=409
            )
        entry = _entry_for(provider)
        clean_base = _clean_base_url(
            base_url if base_url is not None else state.base_url,
            required=entry.id == CUSTOM_PROVIDER,
        )
        _reset_downstream(state)
        state.provider = entry.id
        state.auth_kind = entry.auth_kind
        state.engine = default_engine_for_provider(entry.id)
        state.base_url = clean_base
        state.step = "credentials" if entry.auth_kind == "api_key" else "discover"
        await store.save(state)
        return state


async def submit_credentials(
    store: SetupWizardStore,
    token: str,
    api_key: str,
    *,
    base_url: str | None = None,
    validator: ValidateKey | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> SetupWizardState:
    """Step 2 — capture and verify an API key, never persisting it yet.

    The key is verified with a cheap model-list call. A rejected key is a hard
    error; a provider that has no list adapter to verify against is accepted
    with a notice, because discovery will surface the real limitation next.
    """
    state = await require_state(store, token)
    async with state.lock:
        if state.step != "credentials":
            raise _out_of_order(state, "credentials")
        entry = provider_entry(state.provider or "")
        if entry is None or entry.auth_kind != "api_key":
            raise SetupWizardError(
                "not_applicable",
                "This provider does not take an API key.",
                status_code=409,
                step=state.step,
            )
        clean = (api_key or "").strip()
        if not clean:
            raise SetupWizardError(
                "missing_key",
                "An API key is required for this provider.",
                step="credentials",
            )
        if base_url is not None:
            state.base_url = _clean_base_url(base_url, required=entry.id == CUSTOM_PROVIDER)

        result = await (validator or _validate_key)(entry.id, clean, timeout=timeout)
        kind = getattr(result, "kind", "")
        if kind == "valid":
            state.api_key = clean
            state.credential_verified = True
            state.credential_notice = None
        elif kind == "unsupported":
            # No model-list adapter to test against (e.g. an engine-catalog
            # provider). Accept the value rather than dead-ending; discovery
            # offers the manual path if it cannot enumerate models either.
            state.api_key = clean
            state.credential_verified = False
            state.credential_notice = (
                getattr(result, "message", "")
                or "This provider cannot verify keys; continuing unverified."
            )
        elif kind in ("network_unreachable", "timeout"):
            raise SetupWizardError(
                "credential_unverified",
                "Could not reach the provider to verify the key. Try again.",
                step="credentials",
            )
        elif kind == "invalid_key":
            raise SetupWizardError(
                "invalid_key",
                "The provider rejected this API key.",
                step="credentials",
            )
        elif kind == "missing_key":
            raise SetupWizardError(
                "missing_key", "An API key is required for this provider.", step="credentials"
            )
        else:
            raise SetupWizardError(
                "credential_unverified",
                getattr(result, "message", "") or "The API key could not be verified.",
                step="credentials",
            )

        state.step = "discover"
        await store.save(state)
        return state


async def run_discovery(
    store: SetupWizardStore,
    token: str,
    *,
    discoverer: DiscoverModels | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> tuple[SetupWizardState, ModelDiscoveryResult | None]:
    """Step 3 — ask the provider what it offers.

    A failed discovery is not a dead end: the state stays on ``discover`` with
    ``manual_entry_allowed`` set, so the caller can retry or enter a model id by
    hand. A successful discovery with zero models is treated the same way.
    """
    state = await require_state(store, token)
    async with state.lock:
        if state.step != "discover":
            raise _out_of_order(state, "discover")
        entry = provider_entry(state.provider or "")
        if entry is None:
            raise _entry_for(state.provider)
        try:
            result = await (discoverer or _discover)(
                entry.id,
                api_key=state.api_key,
                base_url=state.base_url,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001 — discovery is total by contract
            result = ModelDiscoveryResult(
                ok=False,
                provider=entry.id,
                error=f"{entry.label} discovery failed ({type(exc).__name__}).",
                error_kind="unexpected",
            )

        if result.ok and result.models:
            state.discovered_models = result.models
            state.discovery_error = None
            state.discovery_error_kind = None
            state.manual_entry_allowed = False
            state.step = "model"
        else:
            if result.ok:
                kind = "empty"
                message = f"{entry.label} returned no models."
            else:
                kind = result.error_kind or "unexpected"
                message = result.error or f"{entry.label} model discovery failed."
            state.discovered_models = ()
            state.discovery_error_kind = kind
            state.discovery_error = message
            state.manual_entry_allowed = True
            # Stay on discovery: retry and manual entry are both available.
        await store.save(state)
        return state, result


async def choose_model(
    store: SetupWizardStore,
    token: str,
    model_id: str,
    *,
    manual: bool = False,
) -> SetupWizardState:
    """Step 4 — select a default model.

    When discovery succeeded, only a model the provider actually offered is
    accepted. When discovery failed, a hand-entered id is allowed because the
    offered list is unknown — that is the manual-entry escape hatch.
    """
    state = await require_state(store, token)
    async with state.lock:
        clean = (model_id or "").strip()
        if not clean:
            raise SetupWizardError(
                "no_model_selected", "Choose a model to continue.", step=state.step
            )
        if state.step == "model":
            offered = {model.id: model for model in state.discovered_models}
            if clean not in offered:
                raise SetupWizardError(
                    "model_not_offered",
                    f"{clean!r} was not offered by this provider.",
                    step="model",
                )
            option = offered[clean]
            state.selected_model_label = option.label or clean
            state.selected_model_context = option.context_window
        elif state.step == "discover" and state.manual_entry_allowed:
            if not manual:
                raise SetupWizardError(
                    "model_not_offered",
                    "Discovery did not complete; submit a model id manually to continue.",
                    step=state.step,
                )
            state.selected_model_label = clean
            state.selected_model_context = None
        else:
            raise _out_of_order(state, "model")
        state.selected_model_id = clean
        state.step = "finish"
        await store.save(state)
        return state


# ── Finish: the only step that writes ──────────────────────────────────────


async def _ensure_backend(
    pool: asyncpg.Pool,
    organization_id: str,
    provider: str,
    engine: str,
    *,
    base_url: str | None,
    model_id: str,
) -> tuple[dict[str, Any], bool]:
    """Return an org-owned backend for ``(engine, provider)``, creating if needed.

    An equivalent backend (same organization, engine and provider) is reused and
    its non-secret config is refreshed, so re-running setup cannot duplicate a
    provider row. Every read and write is scoped to ``organization_id``; there is
    no shared/NULL-org branch here because :class:`BackendRepository` refuses to
    operate without an organization.
    """
    from lucent.db.backends import BackendRepository

    repo = BackendRepository(pool)
    existing = [
        row
        for row in await repo.list(org_id=organization_id, engine=engine, provider=provider)
        if row.get("organization_id") is not None
    ]
    config: dict[str, Any] = {}
    if base_url:
        config["base_url"] = base_url
    if model_id:
        config["model"] = model_id

    if existing:
        row = existing[0]
        merged = dict(row.get("config") or {})
        merged.update(config)
        changed = merged != (row.get("config") or {}) or not row.get("is_enabled", True)
        if changed:
            updated = await repo.update(
                str(row["id"]), config=merged, is_enabled=True, org_id=organization_id
            )
            if updated is not None:
                row = updated
        return row, False

    row = await repo.create(
        name=f"{provider}-setup",
        engine=engine,
        provider=provider,
        config=config,
        is_enabled=True,
        org_id=organization_id,
    )
    return row, True


async def _ensure_model(
    pool: asyncpg.Pool,
    organization_id: str,
    provider: str,
    model_id: str,
    *,
    label: str | None,
    context_window: int | None,
    engine: str,
    backend_id: str | None,
    user_id: str | None,
) -> str:
    """Make ``model_id`` an enabled, org-owned, granted model; return its id.

    A model the provider offered but the registry does not know is created as an
    org-owned row. A shared registry row is cloned into the org rather than
    promoted, because ``models.id`` is global and promoting it would take the
    model away from every other tenant. Any id that collides with another
    organization's row is scoped to this org.
    """
    from lucent.db.models import ModelRepository
    from lucent.services import org_providers

    repo = ModelRepository(pool)
    row = await repo.get_model(model_id)

    def _create() -> Any:
        return org_providers.create_model(
            pool,
            organization_id,
            model_id=model_id,
            provider=provider,
            name=label or model_id,
            engine=engine,
            backend_id=backend_id,
            context_window=int(context_window or 0),
            is_enabled=True,
            grant_to_org=True,
            granted_by=user_id,
            scope_id_on_collision=True,
        )

    if row is None:
        created = await _create()
        return str(created["id"])

    owner = str(row.get("organization_id") or "")
    if owner and owner != str(organization_id):
        # Another tenant owns this id; take a scoped row rather than steal it.
        created = await _create()
        return str(created["id"])

    # Owned by this org, or shared: enable it and make sure the org can read it.
    granted = await org_providers.grant_model_to_org(
        pool, organization_id, model_id, granted_by=user_id
    )
    return str(granted["model_id"])


async def finish_setup(
    pool: asyncpg.Pool,
    store: SetupWizardStore,
    token: str,
    *,
    organization_id: str | None = None,
    user_id: str | None = None,
    credential_writer: Callable[..., Awaitable[ProviderCredentialReference | Any]] | None = None,
) -> dict[str, Any]:
    """Step 5 — commit the chosen provider for the organization.

    Order matters: validation first, then the credential, then the backend, the
    model and the default. If a newly created backend cannot be completed, it is
    removed again rather than left as a half-written provider. A backend that
    already existed is reused untouched.

    Re-submitting a completed flow returns the recorded result; it does not
    create a second row.
    """
    state = await require_state(store, token)
    async with state.lock:
        if state.step == _DONE:
            return dict(state.result or {})
        if state.step != "finish":
            raise _out_of_order(state, "finish")

        org = str(organization_id or state.organization_id or "").strip()
        if not org:
            raise SetupWizardError(
                "no_organization",
                "Setup must be completed by a user with an organization.",
                status_code=409,
            )
        entry = _entry_for(state.provider)
        if not state.selected_model_id:
            raise SetupWizardError(
                "no_model_selected", "Choose a model before finishing.", step="finish"
            )
        engine = state.engine or default_engine_for_provider(entry.id)
        if not engine:
            raise SetupWizardError(
                "provider_unavailable",
                f"No implemented engine can run {entry.label}.",
                step="finish",
            )
        from lucent.llm.engine_injection import provider_allowed_for_engine

        if not provider_allowed_for_engine(engine, entry.id):
            raise SetupWizardError(
                "provider_unavailable",
                f"Engine '{engine}' cannot run {entry.label}.",
                step="finish",
            )

        credential_ref: ProviderCredentialReference | None = None
        if entry.auth_kind == "api_key":
            if not state.api_key:
                raise SetupWizardError(
                    "missing_key",
                    "An API key is required for this provider.",
                    step="finish",
                )
            writer = credential_writer or store_provider_api_key
            credential_ref = await writer(org, entry.id, state.api_key)

        backend, created = await _ensure_backend(
            pool,
            org,
            entry.id,
            engine,
            base_url=state.base_url,
            model_id=state.selected_model_id,
        )
        try:
            from lucent.services import org_settings

            target_model_id = await _ensure_model(
                pool,
                org,
                entry.id,
                state.selected_model_id,
                label=state.selected_model_label,
                context_window=state.selected_model_context,
                engine=engine,
                backend_id=str(backend.get("id")) if backend.get("id") else None,
                user_id=user_id,
            )
            await org_settings.update_setting(
                pool,
                org,
                "models.default_model",
                value=target_model_id,
                actor_user_id=user_id,
            )
        except Exception:
            if created and backend.get("id"):
                try:
                    from lucent.db.backends import BackendRepository

                    await BackendRepository(pool).delete(str(backend["id"]), org_id=org)
                except Exception:  # noqa: BLE001 — best-effort compensation
                    logger.warning(
                        "Could not roll back backend %s after a failed finish",
                        backend.get("id"),
                        exc_info=True,
                    )
            raise

        state.step = _DONE
        state.result = {
            "provider": entry.id,
            "engine": engine,
            "backend_id": str(backend["id"]) if backend.get("id") else None,
            "backend_created": created,
            "model_id": target_model_id,
            "default_model": target_model_id,
            "credential": (credential_ref.to_public_dict() if credential_ref is not None else None),
        }
        state.api_key = None
        await store.save(state)
        logger.info(
            "Setup wizard finished organization=%s provider=%s engine=%s backend=%s model=%s",
            org,
            entry.id,
            engine,
            state.result["backend_id"],
            target_model_id,
        )
        return dict(state.result)


# ── Provider options for the chooser ───────────────────────────────────────


async def provider_options(
    pool: asyncpg.Pool,
    organization_id: str,
    *,
    base_url: str | None = None,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
) -> list[dict[str, Any]]:
    """Every provider a wizard may offer, with honest availability.

    Ollama (and any other local endpoint) is probed live; key-based providers
    are reported by whether this organization already holds a credential. No
    provider is ever assumed available.
    """
    configured: dict[str, bool] = {}
    try:
        from lucent.services import org_providers

        for item in await org_providers.list_credentials(pool, organization_id):
            configured[str(item["provider"])] = bool(item["configured"])
    except Exception:  # noqa: BLE001 — the chooser must still render
        logger.warning("Could not read provider credentials for setup", exc_info=True)
        configured = {}

    entries = provider_entries(require_engine=True)

    async def describe(entry: Any) -> dict[str, Any]:
        availability = await probe_provider_availability(
            entry,
            base_url=base_url if entry.availability_kind in ("ollama_http", "http") else None,
            credential_present=configured.get(entry.id, False),
            timeout=probe_timeout,
        )
        return {
            "id": entry.id,
            "label": entry.label,
            "group": entry.group,
            "auth_kind": entry.auth_kind,
            "engines": list(entry.engines),
            "discovery_kind": entry.discovery_kind,
            "discovery_supported": entry.discovery_kind not in ("none", "engine_catalog"),
            "credential_configured": configured.get(entry.id, False),
            "availability": {
                "available": availability.available,
                "status": availability.status,
                "detail": availability.detail,
                "version": availability.version,
            },
        }

    return list(await asyncio.gather(*(describe(entry) for entry in entries)))


async def wizard_payload(
    pool: asyncpg.Pool,
    state: SetupWizardState,
    *,
    base_url: str | None = None,
) -> dict[str, Any]:
    """The state plus the provider chooser, ready to serialize."""
    payload = state.to_public_dict()
    payload["providers"] = await provider_options(
        pool, state.organization_id or "", base_url=base_url
    )
    return payload
