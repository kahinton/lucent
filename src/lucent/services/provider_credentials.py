"""Onboarding write/read path for provider API keys.

A provider key entered during setup lands in the configured secret provider at
the canonical key the engines and model discovery already read
(``model_providers.<provider>.api_key``), scoped to the organization as a
system-managed secret. Production credentials use the same mechanism, so there
is no second store to keep in sync and no database column of plaintext keys.

Three rules this module exists to enforce:

* **A write returns a reference, never the key.** :class:`ProviderCredentialReference`
  has no value field, so a caller cannot accidentally serialise the plaintext
  into a task report or an HTTP response.
* **Rotation is an overwrite.** The canonical key is unique per organization, so
  storing a new key replaces the old one rather than leaving a stale second row.
* **Errors and logs carry no key material.** Validation messages are redacted on
  the way out, and exception text never echoes the supplied value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from lucent.llm.provider_catalog import (
    DEFAULT_DISCOVERY_TIMEOUT,
    ModelDiscoveryResult,
    discover_provider_models,
)
from lucent.logging import get_logger
from lucent.model_discovery import (
    ModelProviderCredentialDefinition,
    model_provider_credential_definition,
    model_provider_secret_scope,
)
from lucent.secrets import SECRET_REF_PREFIX, SecretProvider, SecretRegistry

logger = get_logger(__name__)

ValidationKind = Literal[
    "valid",
    "invalid_key",
    "network_unreachable",
    "timeout",
    "provider_error",
    "unsupported",
    "missing_key",
]

REDACTED = "[REDACTED]"


class ProviderCredentialError(ValueError):
    """Invalid provider or credential input. Never carries the key value."""


@dataclass(frozen=True, slots=True)
class ProviderCredentialReference:
    """Handle for a stored provider key — deliberately value-free."""

    provider: str
    secret_key: str
    configured: bool = True

    @property
    def reference(self) -> str:
        """The ``secret://`` reference production configs use."""
        return f"{SECRET_REF_PREFIX}{self.secret_key}"

    def to_public_dict(self) -> dict[str, object]:
        """A task-report / response-safe projection. Contains no key material."""
        return {
            "provider": self.provider,
            "reference": self.reference,
            "configured": self.configured,
        }


@dataclass(frozen=True, slots=True)
class ProviderKeyValidation:
    """Outcome of a cheap authenticated model-list call for a candidate key."""

    provider: str
    ok: bool
    kind: ValidationKind
    message: str = ""
    model_count: int = 0

    def to_public_dict(self) -> dict[str, object]:
        """A task-report / response-safe projection. Contains no key material."""
        return {
            "provider": self.provider,
            "ok": self.ok,
            "kind": self.kind,
            "message": self.message,
            "model_count": self.model_count,
        }


def redact_secret(text: str, secret: str | None) -> str:
    """Replace an occurrence of ``secret`` in ``text`` with ``[REDACTED]``.

    Defence in depth for text produced outside this module (provider error
    strings, downstream exception messages). The key is never included in text
    we generate, but anything leaving the process passes through here.
    """
    if not text or not secret:
        return text
    return text.replace(secret, REDACTED)


def _definition(provider: str) -> ModelProviderCredentialDefinition | None:
    """Canonical credential definition for ``provider``, or None if it has none."""
    return model_provider_credential_definition(provider)


def _require_definition(provider: str) -> ModelProviderCredentialDefinition:
    definition = _definition(provider)
    if definition is None:
        # The provider name is not secret material; the supplied key never is.
        raise ProviderCredentialError(
            f"Provider '{(provider or '').strip().lower()}' has no API-key credential."
        )
    return definition


async def store_provider_api_key(
    organization_id: str,
    provider: str,
    api_key: str,
    *,
    secret_provider: SecretProvider | None = None,
) -> ProviderCredentialReference:
    """Store (or rotate) one provider key for one organization.

    Returns a :class:`ProviderCredentialReference` — the key itself is not
    returned. Overwriting the canonical key is the rotation path: the secret
    provider upserts on ``(key, organization)``, so the previous value cannot
    survive as a stale row.
    """
    definition = _require_definition(provider)
    clean = (api_key or "").strip()
    if not clean:
        raise ProviderCredentialError("An API key is required.")

    store = secret_provider or SecretRegistry.get()
    scope = model_provider_secret_scope(str(organization_id))
    try:
        await store.set(definition.secret_key, clean, scope)
    except Exception as exc:  # noqa: BLE001 — one redacted error boundary
        # A provider implementation must not echo the value; this boundary makes
        # that a hard guarantee rather than a convention. The cause is dropped so
        # a hostile provider message cannot leak it through a traceback chain.
        raise ProviderCredentialError(
            redact_secret(
                f"Could not store the {definition.name} credential ({type(exc).__name__}).",
                clean,
            )
        ) from None

    reference = ProviderCredentialReference(
        provider=definition.provider, secret_key=definition.secret_key
    )
    logger.info(
        "Stored provider credential provider=%s organization_id=%s reference=%s",
        definition.provider,
        organization_id,
        reference.reference,
    )
    return reference


async def read_provider_api_key(
    provider: str,
    *,
    organization_id: str,
    secret_provider: SecretProvider | None = None,
) -> str | None:
    """Read the stored key for request-time provider calls, or ``None``.

    Internal use only: the return value is plaintext so it can be placed in an
    HTTP header. Do not log it, return it from an endpoint, or put it in a task
    report — :func:`store_provider_api_key` returns the reference for that.
    """
    definition = _definition(provider)
    if definition is None:
        return None
    store = secret_provider or SecretRegistry.get()
    value = await store.get(
        definition.secret_key, model_provider_secret_scope(str(organization_id))
    )
    if value and value.strip():
        return value.strip()
    return None


async def validate_provider_api_key(
    provider: str,
    api_key: str,
    *,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> ProviderKeyValidation:
    """Confirm a candidate key works with a cheap model-list call.

    Never raises for provider/network/key problems: every outcome is a typed
    :class:`ProviderKeyValidation`. The distinctions callers act on are
    ``invalid_key`` (the provider rejected the credential), ``network_unreachable``
    / ``timeout`` (no usable answer), and ``provider_error`` (the provider
    answered with a fault or unusable payload).
    """
    definition = _definition(provider)
    canonical = definition.provider if definition else (provider or "").strip().lower()
    if definition is None:
        return ProviderKeyValidation(
            provider=canonical,
            ok=False,
            kind="unsupported",
            message="This provider has no API-key credential to validate.",
        )

    clean = (api_key or "").strip()
    if not clean:
        return ProviderKeyValidation(
            provider=canonical,
            ok=False,
            kind="missing_key",
            message="An API key is required.",
        )

    try:
        result = await discover_provider_models(definition.provider, api_key=clean, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — validation is total by contract
        # Deliberately no str(exc): an upstream message could embed the key.
        return ProviderKeyValidation(
            provider=definition.provider,
            ok=False,
            kind="provider_error",
            message=f"{definition.provider} model list could not be verified "
            f"({type(exc).__name__}).",
        )
    outcome = _classify(definition.provider, result)
    return ProviderKeyValidation(
        provider=outcome.provider,
        ok=outcome.ok,
        kind=outcome.kind,
        message=redact_secret(outcome.message, clean),
        model_count=outcome.model_count,
    )


def _classify(provider: str, result: ModelDiscoveryResult) -> ProviderKeyValidation:
    """Map a :class:`ModelDiscoveryResult` to a validation outcome."""
    if result.ok:
        return ProviderKeyValidation(
            provider=provider,
            ok=True,
            kind="valid",
            message=f"{provider} accepted the key.",
            model_count=len(result.models),
        )

    kind = result.error_kind
    error = result.error or ""
    if kind == "no_credential":
        validation_kind: ValidationKind = "missing_key"
    elif kind == "network":
        validation_kind = "network_unreachable"
    elif kind == "timeout":
        validation_kind = "timeout"
    elif kind == "http":
        # A rejected credential is the actionable case; every other status is
        # the provider's fault, not the caller's key.
        validated = result.status_code in (401, 403)
        validation_kind = "invalid_key" if validated else "provider_error"
    elif kind == "unsupported":
        validation_kind = "unsupported"
    else:
        validation_kind = "provider_error"
    return ProviderKeyValidation(
        provider=provider,
        ok=False,
        kind=validation_kind,
        message=error or f"{provider} model list could not be verified.",
    )
