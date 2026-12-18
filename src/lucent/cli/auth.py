"""Browser-assisted authentication flows for ``lucent-cli``.

Two flows obtain a ``cli``-scoped key without the user ever pasting one, and
the configured host decides which one runs by default:

* **PKCE loopback (default for a local host).** RFC 7636. A ``code_verifier``
  is generated locally, its S256 challenge goes into the authorize URL, a
  single-purpose HTTP server listens on ``127.0.0.1`` for the redirect, and
  the code is exchanged for the key. This is the preferred flow when the
  browser and the CLI share a machine: the credential only ever travels from
  the browser back to a listener the CLI opened, on loopback.
* **Device code (default for a remote host, or ``--device``).** RFC 8628. The
  CLI prints a short user code and a verification URL to stdout, then polls at
  the server's interval. It is the only flow that works when the browser is on
  a different machine: a loopback redirect lands on the browser's host, not
  the CLI's.

``--loopback`` and ``--device`` override the classification. Neither flow ever
falls back to the other silently — a fallback would hide which credential path
was used. An explicit loopback choice that cannot work (a listener that cannot
bind, a browser that will not launch, a browser that never returns) fails with
a message naming ``--device`` and the different-machines diagnosis.

Design decisions worth knowing before editing this module:

* **The redirect always names ``127.0.0.1``, never ``localhost``.** If the OS
  resolves ``localhost`` to ``::1`` while the listener is bound to IPv4, the
  browser connects to nothing and the flow hangs until it times out. Binding
  and redirecting both use the numeric IPv4 literal, so no name resolution —
  and no IPv6 preference — is involved.
* **The listener uses port 0.** The kernel picks a free port, so "port already
  in use" is not a race we have to lose; a genuine bind refusal is still
  reported explicitly.
* **A failure never falls back to the device flow.** The error message names
  ``--device`` so the human can decide, but the program does not silently
  trade a phishing-resistant flow for a phishable one.
* **Host classification fails toward remote.** A host that cannot be resolved
  is treated as REMOTE, so an unusual DNS setup selects the flow that works
  from anywhere instead of one that only works locally.
* **The key is written through :mod:`lucent.cli.config`** (``0600``, symlink
  refused) and is never printed, logged, or placed in ``--json`` output.

Server contract note: logout revokes the key through
``POST /api/auth/cli/revoke``. The server's CLI-auth router currently ships
the two login flows but **not** the revoke endpoint, so on this build logout
fails loudly and leaves the local credential in place rather than pretending
the key is gone.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import ipaddress
import os
import re
import secrets
import socket
import sys
import tempfile
import time
import urllib.parse
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from lucent.cli.client import ApiClient, ApiError
from lucent.cli.config import CliConfig, config_path, ensure_config_file
from lucent.cli.errors import CliError

#: Name shown to the human on the approval page.
APPLICATION_NAME = "lucent-cli"

#: Path the browser is redirected to on the loopback listener.
CALLBACK_PATH = "/callback"

#: RFC 7636 verifier entropy: ``token_urlsafe(64)`` yields 86 characters,
#: inside the required 43..128 range with margin against truncation.
VERIFIER_BYTES = 64

#: How long the CLI waits for the browser to come back, in seconds.
LOGIN_TIMEOUT_SECONDS = 300.0

DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

#: Self-revoke endpoint. It is **not** implemented by the server half in this
#: tree; see the module docstring and the logout command.
REVOKE_PATH = "/api/auth/cli/revoke"

_LOOPBACK_HOST = "127.0.0.1"


class AuthError(CliError):
    """A sign-in or sign-out flow could not be completed."""

    code = "auth_error"


class LoopbackBindError(AuthError):
    """The local callback listener could not be bound."""

    code = "loopback_bind_failed"


class CallbackTimeoutError(AuthError):
    """The browser never delivered an authorization response."""

    code = "callback_timeout"


class CallbackRejectedError(AuthError):
    """The browser callback was malformed, mismatched, or an explicit denial."""

    code = "callback_rejected"


class DeviceFlowError(AuthError):
    """The device flow ended without a credential."""

    code = "device_flow_error"


class CredentialStoreError(AuthError):
    """The credential could not be persisted or removed safely."""

    code = "credential_store_error"


# ---------------------------------------------------------------------------
# Host classification and flow selection
# ---------------------------------------------------------------------------


class HostKind(str, Enum):
    """Where the configured host lives, as far as the browser flow can tell."""

    LOCAL = "local"
    REMOTE = "remote"


class AuthFlow(str, Enum):
    """The browser-assisted login flow to run."""

    LOOPBACK = "loopback"
    DEVICE = "device"


def _hostname(host: str) -> str:
    """Extract the hostname from a configured host string, or ``""``."""
    raw = (host or "").strip()
    if not raw:
        return ""
    try:
        # A bare address needs no URL parsing, and a bare IPv6 literal like
        # ``::1`` is not a valid netloc without brackets.
        return str(ipaddress.ip_address(raw))
    except ValueError:
        pass
    if raw.startswith("[") and raw.endswith("]"):
        return raw[1:-1]
    # ``urlsplit`` needs a scheme before it will parse a netloc; a bare
    # ``host:port`` is a valid thing to configure.
    if "://" not in raw:
        raw = f"//{raw}"
    try:
        return urllib.parse.urlsplit(raw).hostname or ""
    except ValueError:
        return ""


def _is_loopback_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    return address.is_loopback


def classify_host(
    host: str, *, resolver: Callable[..., Any] = socket.getaddrinfo
) -> HostKind:
    """Classify *host* as LOCAL (loopback) or REMOTE.

    LOCAL means the hostname is literally ``localhost`` or resolves only to
    loopback addresses (``127.0.0.0/8`` or ``::1``). A literal non-loopback
    address, a name resolving to any non-loopback address, an empty host, and
    a name that cannot be resolved are all REMOTE. Failing toward REMOTE is
    deliberate: the device flow works from anywhere, while loopback only works
    when the browser shares this machine.
    """
    name = _hostname(host)
    if not name:
        return HostKind.REMOTE
    if name.rstrip(".").lower() == "localhost":
        return HostKind.LOCAL

    # A literal address needs no DNS lookup, which keeps the common
    # ``http://127.0.0.1:8766`` default fast and offline-safe.
    try:
        literal = ipaddress.ip_address(name)
    except ValueError:
        literal = None
    if literal is not None:
        return HostKind.LOCAL if literal.is_loopback else HostKind.REMOTE

    try:
        resolved = resolver(name, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return HostKind.REMOTE
    addresses = [info[4][0] for info in resolved if len(info) > 4 and info[4]]
    if not addresses:
        return HostKind.REMOTE
    if all(_is_loopback_address(str(address)) for address in addresses):
        return HostKind.LOCAL
    return HostKind.REMOTE


def choose_flow(
    host: str,
    *,
    force_loopback: bool = False,
    force_device: bool = False,
) -> AuthFlow:
    """Pick the login flow for *host*, honoring an explicit choice.

    LOCAL hosts default to loopback PKCE and everything else to the device
    flow. An explicit ``--loopback`` or ``--device`` wins over the
    classification without consulting DNS.
    """
    if force_loopback and force_device:
        raise AuthError(
            "Choose one sign-in flow: --loopback or --device, not both.",
            exit_code=2,
            code="usage",
        )
    if force_loopback:
        return AuthFlow.LOOPBACK
    if force_device:
        return AuthFlow.DEVICE
    if classify_host(host) is HostKind.REMOTE:
        return AuthFlow.DEVICE
    return AuthFlow.LOOPBACK


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    """The key-minting response, safe to pass around without leaking the key."""

    access_token: str = field(repr=False)
    token_type: str = "Bearer"
    expires_in: int | None = None
    scopes: tuple[str, ...] = ("cli",)
    key_name: str | None = None
    organization_id: str | None = None

    @classmethod
    def from_payload(cls, payload: Any) -> Credential:
        """Build a credential from the server's token response.

        A response without a usable token is an error: the caller must never
        believe a login succeeded because an HTTP status was 200.
        """
        if not isinstance(payload, Mapping):
            raise AuthError("The server returned an unexpected token response.")
        token = payload.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise AuthError(
                "The server did not return an access token. No credential was stored."
            )
        raw_scopes = payload.get("scopes")
        if isinstance(raw_scopes, (list, tuple)):
            scopes = tuple(str(scope) for scope in raw_scopes)
        else:
            scopes = ("cli",)
        expires_in = payload.get("expires_in")
        return cls(
            access_token=token.strip(),
            token_type=str(payload.get("token_type") or "Bearer"),
            expires_in=expires_in if isinstance(expires_in, int) else None,
            scopes=scopes,
            key_name=payload.get("key_name") if isinstance(payload.get("key_name"), str) else None,
            organization_id=(
                payload.get("organization_id")
                if isinstance(payload.get("organization_id"), str)
                else None
            ),
        )


# ---------------------------------------------------------------------------
# PKCE (RFC 7636)
# ---------------------------------------------------------------------------


def generate_code_verifier() -> str:
    """Return a fresh PKCE code verifier in the required 43..128 character range."""
    verifier = secrets.token_urlsafe(VERIFIER_BYTES)
    if not 43 <= len(verifier) <= 128:
        # token_urlsafe lengths are deterministic; this is a programming-error
        # guard, not a runtime condition the user can hit.
        raise AuthError("Generated PKCE verifier has an invalid length.")
    return verifier


def code_challenge_s256(verifier: str) -> str:
    """Return the RFC 7636 S256 challenge for *verifier* (base64url, no padding)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


# ---------------------------------------------------------------------------
# Loopback callback
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallbackResult:
    """The parsed query string of the browser's loopback callback."""

    code: str | None = None
    state: str | None = None
    error: str | None = None


def parse_callback_query(query: str) -> CallbackResult:
    """Parse ``code``, ``state``, and ``error`` out of a callback query string."""
    values = urllib.parse.parse_qs(query, keep_blank_values=True)
    return CallbackResult(
        code=(values.get("code") or [None])[0],
        state=(values.get("state") or [None])[0],
        error=(values.get("error") or [None])[0],
    )


_BROWSER_ERRORS = {
    "access_denied": "Sign-in was cancelled or denied in the browser. No key was created.",
    "invalid_request": "The browser sent an invalid authorization response. Try again.",
    "invalid_scope": "The requested scope was refused by the server. Try again.",
    "server_error": "The server hit an error while authorizing. Try again.",
    "temporarily_unavailable": "The server is temporarily unavailable. Try again shortly.",
}


def require_callback_code(result: CallbackResult, *, expected_state: str) -> str:
    """Validate a callback and return its authorization code.

    Raises:
        CallbackRejectedError: on an explicit OAuth error, a state mismatch (which
            would mean the callback belongs to a different login attempt), or
            a missing code.
    """
    if result.error:
        message = _BROWSER_ERRORS.get(
            result.error,
            f"The browser reported a sign-in error ({result.error}).",
        )
        raise CallbackRejectedError(message)
    if not result.state or not secrets.compare_digest(result.state, expected_state):
        raise CallbackRejectedError(
            "The browser callback did not match this login attempt (state mismatch). "
            "No key was created; try `lucent-cli auth login` again."
        )
    if not result.code:
        raise CallbackRejectedError(
            "The browser callback did not include an authorization code. "
            "Try `lucent-cli auth login` again."
        )
    return result.code


_CALLBACK_SUCCESS_BODY = (
    b"<!doctype html><html><body style=\"font-family: system-ui, sans-serif; "
    b"max-width: 34rem; margin: 4rem auto;\">"
    b"<h1>Signed in</h1><p>You can close this tab and return to your terminal.</p>"
    b"</body></html>"
)


class _CallbackServer(http.server.HTTPServer):
    """Single-request HTTP server that records the loopback redirect query."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type) -> None:
        super().__init__(server_address, handler_cls)
        self.callback_query: str | None = None


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    server: _CallbackServer

    def do_GET(self) -> None:  # noqa: N802 (http.server's required method name)
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != CALLBACK_PATH:
            # Browsers eagerly request /favicon.ico. Anything that is not our
            # callback is answered and ignored so it cannot end the wait.
            self._respond(404, b"Not found")
            return
        self.server.callback_query = parsed.query
        self._respond(200, _CALLBACK_SUCCESS_BODY)

    def _respond(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # The default implementation writes every request to stderr, which
        # would interleave with the CLI's own instructions.
        return


def _start_callback_server() -> _CallbackServer:
    """Bind a listener to a free loopback port."""
    try:
        return _CallbackServer((_LOOPBACK_HOST, 0), _CallbackHandler)
    except OSError as exc:
        raise LoopbackBindError(
            "Could not open a local callback listener on 127.0.0.1 "
            f"({exc}). A firewall or another program may be blocking loopback "
            "sockets. If the browser and the CLI are on different machines, "
            "this flow cannot work: the loopback redirect lands on the "
            "browser's host, not this one. Use `lucent-cli auth login --device` "
            "to sign in remotely."
        ) from exc


_TIMEOUT_MESSAGE = (
    "Timed out waiting for the browser to complete sign-in. If the browser did "
    "not open, copy the URL printed above into one. If you were asked to sign "
    "in first, finish signing in and run `lucent-cli auth login` again. If the "
    "browser and the CLI are on different machines, the loopback redirect "
    "cannot reach this machine — use `lucent-cli auth login --device`, which "
    "works remotely."
)


def _wait_for_callback(server: _CallbackServer, timeout: float) -> str:
    """Block until the callback query arrives or *timeout* elapses."""
    deadline = time.monotonic() + max(float(timeout), 0.0)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CallbackTimeoutError(_TIMEOUT_MESSAGE)
        server.timeout = min(remaining, 0.5)
        server.handle_request()
        if server.callback_query is not None:
            query, server.callback_query = server.callback_query, None
            return query


def _device_name() -> str:
    try:
        name = socket.gethostname().strip()
    except OSError:
        name = ""
    return (name or "unknown-device")[:200]


def build_authorize_url(
    config: CliConfig,
    *,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    device_name: str,
) -> str:
    """Build the browser URL for the PKCE authorize endpoint."""
    query = urllib.parse.urlencode(
        {
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "application_name": APPLICATION_NAME,
            "device_name": device_name,
            "state": state,
        }
    )
    return f"{config.host.rstrip('/')}/api/auth/cli/pkce/authorize?{query}"


def resolve_verification_uri(config: CliConfig, advertised: str) -> str:
    """Return the device-flow URL a human should actually open.

    The server advertises a URL built from its configured public origin
    (``LUCENT_PUBLIC_URL`` first, then the request's forwarded host). A
    genuine public origin is always kept — the deployment knows its public
    address better than the CLI does. But when the advertised origin is
    loopback or unspecified and the CLI is configured against a non-loopback
    host, the value could only have come from a container or proxy rewrite and
    would be unusable in the user's browser, so the configured host's origin
    is used instead.
    """
    target = urllib.parse.urlsplit(advertised)
    if not target.scheme or not target.netloc:
        return advertised
    hostname = target.hostname or ""
    if not hostname:
        return advertised
    try:
        address = ipaddress.ip_address(hostname.split("%", 1)[0])
        unusable = address.is_loopback or address.is_unspecified
    except ValueError:
        unusable = hostname.rstrip(".").lower() == "localhost"
    if not unusable:
        return advertised
    if classify_host(config.host) is not HostKind.REMOTE:
        return advertised
    path = target.path or "/api/auth/cli/device"
    query = f"?{target.query}" if target.query else ""
    return f"{config.host.rstrip('/')}{path}{query}"


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


# ---------------------------------------------------------------------------
# PKCE login
# ---------------------------------------------------------------------------


def login_with_pkce(
    config: CliConfig,
    *,
    client: ApiClient | None = None,
    timeout: float = LOGIN_TIMEOUT_SECONDS,
    open_browser: Callable[[str], bool] = webbrowser.open,
    say: Callable[[str], None] = print,
    warn: Callable[[str], None] = _warn,
) -> Credential:
    """Run the RFC 7636 loopback flow and return the minted credential.

    The browser is opened to the server's authorize endpoint; the server (which
    must see a signed-in browser session) redirects to a one-shot listener on
    ``127.0.0.1``; the returned code is exchanged here with the verifier that
    never left this process.
    """
    verifier = generate_code_verifier()
    challenge = code_challenge_s256(verifier)
    state = secrets.token_urlsafe(24)
    device_name = _device_name()

    server = _start_callback_server()
    try:
        port = int(server.server_address[1])
        redirect_uri = f"http://{_LOOPBACK_HOST}:{port}{CALLBACK_PATH}"
        authorize_url = build_authorize_url(
            config,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            state=state,
            device_name=device_name,
        )

        say(f"Opening your browser to sign in to Lucent at {config.host}.")
        say(f"If it does not open, visit this URL:\n  {authorize_url}")
        say(
            "If you are asked to sign in first, finish signing in and then run "
            "`lucent-cli auth login` again (this server does not return to the "
            "authorization page automatically)."
        )

        try:
            opened = bool(open_browser(authorize_url))
        except Exception as exc:  # webbrowser backends raise on headless hosts
            opened = False
            warn(f"Could not launch a browser automatically ({exc}).")
        if not opened:
            warn(
                "No browser was launched. If your browser is on a different "
                "machine, the loopback redirect cannot reach this listener — "
                "run `lucent-cli auth login --device` instead. Otherwise open "
                "the URL above manually to continue."
            )

        query = _wait_for_callback(server, timeout)
    finally:
        server.server_close()

    code = require_callback_code(
        parse_callback_query(query), expected_state=state
    )

    owns_client = client is None
    exchange_client = client or ApiClient(replace(config, api_key=None))
    try:
        try:
            payload = exchange_client.post(
                "/api/auth/cli/pkce/exchange",
                json={
                    "code": code,
                    "code_verifier": verifier,
                    # Sending the redirect URI makes the server prove it is the
                    # same one the code was issued for.
                    "redirect_uri": redirect_uri,
                },
            )
        except ApiError as exc:
            raise AuthError(f"Sign-in could not be completed: {exc}") from exc
    finally:
        if owns_client:
            exchange_client.close()

    return Credential.from_payload(payload)


# ---------------------------------------------------------------------------
# Device login (RFC 8628)
# ---------------------------------------------------------------------------

_EXPIRED_MESSAGE = (
    "This sign-in code expired before it was approved. Run "
    "`lucent-cli auth login --device` to get a new one."
)


def login_with_device(
    config: CliConfig,
    *,
    client: ApiClient | None = None,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] = print,
    open_browser: Callable[[str], bool] | None = None,
    max_polls: int | None = None,
) -> Credential:
    """Run the RFC 8628 device flow and return the minted credential.

    The verification URL and user code are printed before anything
    browser-related happens, because this is the flow that works over SSH and
    a printed code is the whole contract. ``open_browser`` is optional and
    strictly best-effort: a same-machine caller may use it, and any failure or
    exception is ignored so it can never change the outcome.

    ``max_polls`` is a hard stop for tests and for a caller that does not want
    an unbounded wait; production uses the server's ``expires_in`` deadline.
    """
    owns_client = client is None
    api = client or ApiClient(replace(config, api_key=None))
    try:
        try:
            start = api.post(
                "/api/auth/cli/device",
                json={
                    "application_name": APPLICATION_NAME,
                    "device_name": _device_name(),
                },
            )
        except ApiError as exc:
            raise DeviceFlowError(
                f"Could not start device sign-in: {exc}"
            ) from exc

        if not isinstance(start, Mapping):
            raise DeviceFlowError("The server returned an unexpected device response.")
        device_code = start.get("device_code")
        user_code = start.get("user_code")
        verification_uri = start.get("verification_uri")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (device_code, user_code, verification_uri)
        ):
            raise DeviceFlowError(
                "The server returned an incomplete device authorization response."
            )

        interval = _positive_int(start.get("interval"), default=5)
        expires_in = _positive_int(start.get("expires_in"), default=600)
        verification_uri = resolve_verification_uri(config, verification_uri)

        # Print first, and unconditionally: over SSH the printed URL/code are
        # the only thing the user can act on.
        say("To sign in, open this URL in a browser:")
        say(f"  {verification_uri}")
        say("and enter this code:")
        say(f"  {user_code}")
        say(
            "If you are asked to sign in first, finish signing in and then open "
            "the URL again to enter the code."
        )
        if open_browser is not None:
            try:
                open_browser(verification_uri)
            except Exception:
                # Auto-open is a convenience, never a precondition.
                pass
        say("Waiting for approval...")

        deadline = time.monotonic() + expires_in
        polls = 0
        while True:
            if max_polls is not None and polls >= max_polls:
                raise DeviceFlowError(
                    "Gave up waiting for device approval. Run "
                    "`lucent-cli auth login --device` to try again."
                )
            if time.monotonic() >= deadline:
                raise DeviceFlowError(_EXPIRED_MESSAGE)

            sleep(interval)
            polls += 1
            try:
                payload = api.post(
                    "/api/auth/cli/token",
                    json={
                        "device_code": device_code,
                        "grant_type": DEVICE_GRANT_TYPE,
                    },
                )
            except ApiError as exc:
                error = (exc.error_code or "").strip()
                if error == "authorization_pending":
                    continue
                if error == "slow_down":
                    # RFC 8628 §3.5: back off for this and every subsequent
                    # poll. Doubling (capped) is the conservative reading.
                    interval = min(interval * 2, 60)
                    continue
                if error == "access_denied":
                    raise DeviceFlowError(
                        "Sign-in was denied in the browser. No key was created. "
                        "Run `lucent-cli auth login --device` again when you are ready."
                    ) from exc
                if error == "expired_token":
                    raise DeviceFlowError(_EXPIRED_MESSAGE) from exc
                if error == "invalid_grant":
                    raise DeviceFlowError(
                        "This device sign-in is no longer valid. Run "
                        "`lucent-cli auth login --device` to start over."
                    ) from exc
                raise
            return Credential.from_payload(payload)
    finally:
        if owns_client:
            api.close()


def _positive_int(value: Any, *, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


# ---------------------------------------------------------------------------
# Credential storage
# ---------------------------------------------------------------------------


def store_api_key(config: CliConfig, key: str) -> Path:
    """Write *key* into the active profile and return the config path.

    The file is created (or tightened) through
    :func:`lucent.cli.config.ensure_config_file`, which enforces ``0600`` and
    refuses a symlink, and the replacement itself is written to a private
    temporary file before being atomically moved into place.
    """
    token = (key or "").strip()
    if not token:
        raise CredentialStoreError("Refusing to store an empty API key.")

    path = config.config_path or config_path()
    if path.is_symlink():
        raise CredentialStoreError(f"Refusing to use symlinked config file {path}")

    try:
        ensure_config_file(path)
        text = path.read_text(encoding="utf-8")
        updated = _set_api_key(text, profile=config.profile, key=token)
        _write_private(path, updated)
    except OSError as exc:
        raise CredentialStoreError(
            f"Could not write the credential to {path}: {exc}"
        ) from exc
    return path


def clear_api_key(config: CliConfig) -> bool:
    """Remove the stored key from the active profile.

    Returns ``True`` when a key was actually removed. File permissions are
    re-tightened to ``0600`` after the edit.
    """
    path = config.config_path or config_path()
    if path.is_symlink():
        raise CredentialStoreError(f"Refusing to use symlinked config file {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise CredentialStoreError(f"Could not read {path}: {exc}") from exc

    updated = _remove_api_key(text, profile=config.profile)
    if updated == text:
        return False
    try:
        _write_private(path, updated)
    except OSError as exc:
        raise CredentialStoreError(f"Could not update {path}: {exc}") from exc
    return True


_API_KEY_LINE = re.compile(r"^\s*api_key\s*=")
_TABLE_LINE = re.compile(r"^\s*\[\[?")
_TABLE_NAME = re.compile(r"^\s*\[\[?\s*(?P<name>[^\]]+?)\s*\]\]?\s*(?:#.*)?$")
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\f", "\\f")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _profile_header(profile: str) -> str:
    if _BARE_KEY.fullmatch(profile):
        return f"[profiles.{profile}]"
    return f"[profiles.{_toml_string(profile)}]"


def _table_name(line: str) -> str | None:
    match = _TABLE_NAME.match(line)
    return match.group("name").strip() if match else None


def _find_profile_header(lines: list[str], profile: str) -> int | None:
    for index, line in enumerate(lines):
        name = _table_name(line)
        if name is None or not name.startswith("profiles."):
            continue
        rest = name[len("profiles."):].strip()
        if len(rest) >= 2 and rest.startswith('"') and rest.endswith('"'):
            rest = rest[1:-1]
        if rest == profile:
            return index
    return None


def _first_table_index(lines: list[str]) -> int:
    for index, line in enumerate(lines):
        if _TABLE_LINE.match(line):
            return index
    return len(lines)


def _set_api_key(text: str, *, profile: str | None, key: str) -> str:
    """Put ``api_key = "<key>"`` in the section config resolution reads."""
    entry = f"api_key = {_toml_string(key)}\n"
    lines = text.splitlines(keepends=True)

    if profile is None:
        # A profile-less file keeps its keys at the top level, which must come
        # before the first table header.
        end = _first_table_index(lines)
        for index in range(end):
            if _API_KEY_LINE.match(lines[index]):
                lines[index] = entry
                return "".join(lines)
        lines.insert(end, entry)
        return "".join(lines)

    header = _find_profile_header(lines, profile)
    if header is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.append(f"{_profile_header(profile)}\n")
        lines.append(entry)
        return "".join(lines)

    end = len(lines)
    for index in range(header + 1, len(lines)):
        if _TABLE_LINE.match(lines[index]):
            end = index
            break
    # A file may end immediately after the header with no trailing newline;
    # inserting after it must not concatenate the key onto the header line.
    if not lines[header].endswith("\n"):
        lines[header] += "\n"
    for index in range(header + 1, end):
        if _API_KEY_LINE.match(lines[index]):
            lines[index] = entry
            return "".join(lines)
    lines.insert(header + 1, entry)
    return "".join(lines)


def _remove_api_key(text: str, *, profile: str | None) -> str:
    lines = text.splitlines(keepends=True)

    if profile is None:
        end = _first_table_index(lines)
        start = 0
    else:
        header = _find_profile_header(lines, profile)
        if header is None:
            return text
        start = header + 1
        end = len(lines)
        for index in range(header + 1, len(lines)):
            if _TABLE_LINE.match(lines[index]):
                end = index
                break

    kept = [
        line
        for index, line in enumerate(lines)
        if not (start <= index < end and _API_KEY_LINE.match(line))
    ]
    return "".join(kept)


def _write_private(path: Path, text: str) -> None:
    """Atomically replace *path* with a ``0600`` file containing *text*."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".config-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)
