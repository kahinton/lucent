"""``lucent-cli auth`` — sign in, inspect the session, and sign out.

``login`` picks its flow from the configured host: a local (loopback) host
defaults to PKCE loopback, anything else defaults to the device flow, which is
the one that works when the browser is on a different machine. ``--loopback``
and ``--device`` override that classification. ``status`` reports the local
configuration, server health, and whether the stored key is accepted.
``logout`` revokes the key on the server **first** and removes it locally
only after the server confirms; a failed revocation is an error, never a
silent local delete.

Nothing in this module prints the key. ``--json`` output carries the key name,
scope, and expiry, never the token.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

from lucent.cli import emit_json, json_envelope
from lucent.cli.auth import (
    LOGIN_TIMEOUT_SECONDS,
    REVOKE_PATH,
    AuthError,
    AuthFlow,
    choose_flow,
    clear_api_key,
    login_with_device,
    login_with_pkce,
    store_api_key,
)
from lucent.cli.client import ApiAuthError, ApiClient, ApiError, ApiScopeError
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "auth"

#: The only scope this client's login flows can mint (see the server router).
CLI_SCOPE = "cli"


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``auth`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Sign in, check status, and sign out",
        description="Sign in, check status, and sign out.",
    )
    actions = parser.add_subparsers(
        dest="auth_command", metavar="ACTION", required=True
    )

    login = actions.add_parser(
        "login",
        help="Sign in and store a CLI key",
        description=(
            "Sign in and store a CLI key. A local (loopback) host uses the "
            "browser PKCE flow; any other host uses the device flow, which "
            "works when the browser is on a different machine."
        ),
    )
    flow = login.add_mutually_exclusive_group()
    flow.add_argument(
        "--loopback",
        action="store_true",
        help=(
            "Force the browser loopback flow. It only works when the browser "
            "and the CLI are on the same machine; it is the default for a "
            "local host."
        ),
    )
    flow.add_argument(
        "--device",
        action="store_true",
        help=(
            "Force the device-code flow. It is the default for a remote host "
            "and the flow that works when the browser is on another machine."
        ),
    )
    login.add_argument(
        "--timeout",
        type=float,
        default=LOGIN_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=(
            "How long to wait for the browser to return "
            f"(default: {LOGIN_TIMEOUT_SECONDS:g})."
        ),
    )

    actions.add_parser(
        "status",
        help="Show the signed-in identity, host, profile, and key state",
        description="Show the signed-in identity, host, profile, and key state.",
    )
    actions.add_parser(
        "logout",
        help="Revoke the CLI key on the server and clear it locally",
        description=(
            "Revoke the CLI key on the server and remove it from the config. "
            "If the server cannot revoke it, the local key is kept."
        ),
    )
    return parser


def run(
    args: argparse.Namespace,
    config: CliConfig,
    *,
    client: ApiClient | None = None,
    open_browser: Any = None,
    sleep: Any = None,
) -> int:
    """Dispatch an ``auth`` action. Registered as ``COMMANDS['auth']``.

    The keyword-only hooks exist so the flows can be exercised without a real
    browser or real polling delays; the entrypoint only ever passes the first
    two arguments.
    """
    action = getattr(args, "auth_command", None)
    if action == "login":
        return _login(
            args, config, client=client, open_browser=open_browser, sleep=sleep
        )
    if action == "status":
        return _status(args, config, client=client)
    if action == "logout":
        return _logout(args, config, client=client)
    raise CliError(
        "Choose an auth action: login, status, or logout.",
        exit_code=2,
        code="usage",
    )


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _emit(config: CliConfig, *, ok: bool, data: Any = None, error: Any = None) -> None:
    if config.json_output:
        emit_json(json_envelope(command=COMMAND_NAME, ok=ok, data=data, error=error))


def _say(config: CliConfig, message: str) -> None:
    """Print human guidance without corrupting machine-readable stdout."""
    print(message, file=sys.stderr if config.json_output else sys.stdout)


def _note(message: str) -> None:
    print(message, file=sys.stderr)


def _profile_label(config: CliConfig) -> str:
    return config.profile if config.profile is not None else "flat (no profile)"


# ---------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------


def _login(
    args: argparse.Namespace,
    config: CliConfig,
    *,
    client: ApiClient | None = None,
    open_browser: Any = None,
    sleep: Any = None,
) -> int:
    flow = choose_flow(
        config.host,
        force_loopback=bool(getattr(args, "loopback", False)),
        force_device=bool(getattr(args, "device", False)),
    )
    timeout = float(getattr(args, "timeout", LOGIN_TIMEOUT_SECONDS))
    say = lambda message: _say(config, message)  # noqa: E731

    if flow is AuthFlow.DEVICE:
        credential = login_with_device(
            config,
            client=client,
            say=say,
            sleep=sleep if sleep is not None else time.sleep,
            open_browser=open_browser,
        )
    else:
        flow_kwargs: dict[str, Any] = {"client": client, "timeout": timeout, "say": say}
        if open_browser is not None:
            flow_kwargs["open_browser"] = open_browser
        credential = login_with_pkce(config, **flow_kwargs)

    path = store_api_key(config, credential.access_token)

    if os.environ.get("LUCENT_CLI_API_KEY"):
        _note(
            "Note: LUCENT_CLI_API_KEY is set in this shell and takes precedence "
            "over the value stored in the config file."
        )

    data = {
        "action": "login",
        "method": "device" if flow is AuthFlow.DEVICE else "pkce",
        "host": config.host,
        "profile": config.profile,
        "config_path": str(path),
        "key_name": credential.key_name,
        "scopes": list(credential.scopes),
        "expires_in": credential.expires_in,
        "organization_id": credential.organization_id,
    }
    if config.json_output:
        _emit(config, ok=True, data=data)
    else:
        print(f"Signed in to {config.host}.")
        if credential.key_name:
            print(
                f"Key: {credential.key_name} "
                f"(scope: {', '.join(credential.scopes) or CLI_SCOPE})"
            )
        print(f"Credential stored in {path} (mode 0600).")
    return 0


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _status(
    args: argparse.Namespace, config: CliConfig, *, client: ApiClient | None = None
) -> int:
    owns_client = client is None
    api = client or ApiClient(config)
    try:
        reachable = False
        health: str | None = None
        health_error: str | None = None
        try:
            payload = api.get("/api/health")
            reachable = True
            if isinstance(payload, dict) and isinstance(payload.get("status"), str):
                health = payload["status"]
        except ApiError as exc:
            health_error = str(exc)

        key_valid: bool | None = None
        key_error: str | None = None
        identity: dict[str, Any] | None = None
        identity_error: str | None = None

        if not config.api_key:
            pass
        elif not reachable:
            key_error = "not checked — server unreachable"
        else:
            try:
                verify = api.get("/api/auth/verify")
                key_valid = bool(verify.get("valid", True)) if isinstance(verify, dict) else True
            except ApiAuthError as exc:
                key_valid = False
                key_error = str(exc)
            except ApiError as exc:
                key_error = str(exc)

            if key_valid:
                try:
                    me = api.get("/api/users/me")
                    identity = _pick_identity(me)
                except ApiScopeError:
                    # Known server gap: CLI_ALLOWED_ROUTES denies /api/users/me,
                    # so identity is not exposed to a cli-scoped key.
                    identity_error = (
                        "unavailable: the 'cli' key scope does not allow "
                        "/api/users/me on this server build"
                    )
                except ApiError as exc:
                    identity_error = f"unavailable: {_short(str(exc))}"

        data = {
            "action": "status",
            "host": config.host,
            "profile": config.profile,
            "config_path": str(config.config_path) if config.config_path else None,
            "api_key_configured": bool(config.api_key),
            "scope": CLI_SCOPE if config.api_key else None,
            "server": {
                "reachable": reachable,
                "status": health,
                "error": health_error,
            },
            "key_valid": key_valid,
            "key_error": key_error,
            "identity": identity,
            "identity_error": identity_error,
        }

        if config.json_output:
            _emit(config, ok=True, data=data)
        else:
            print(f"Host:      {config.host}")
            profile_path = (
                f" ({config.config_path})" if config.config_path is not None else ""
            )
            print(f"Profile:   {_profile_label(config)}{profile_path}")
            if config.api_key:
                print(f"Key:       configured (scope: {CLI_SCOPE})")
            else:
                print("Key:       not configured")

            if reachable:
                print(f"Server:    {health or 'reachable'}")
            else:
                print(f"Server:    unreachable — {health_error}")

            if not config.api_key:
                print("Key check: not checked (run `lucent-cli auth login`)")
            elif key_valid is True:
                print("Key check: valid")
            elif key_valid is False:
                print(f"Key check: rejected — {key_error}")
            else:
                print(f"Key check: {key_error or 'unknown'}")

            if identity:
                print(f"Identity:  {_identity_label(identity)}")
            elif identity_error:
                print(f"Identity:  {identity_error}")
            elif not config.api_key:
                print("Identity:  not signed in")
            else:
                print("Identity:  unavailable")

        if not config.api_key:
            return 1
        if not reachable:
            return 1
        if key_valid is not True:
            return 1
        return 0
    finally:
        if owns_client:
            api.close()


def _pick_identity(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    fields = ("id", "email", "display_name", "organization_id", "role")
    identity = {name: payload[name] for name in fields if name in payload}
    return identity or None


def _identity_label(identity: dict[str, Any]) -> str:
    display = identity.get("display_name")
    email = identity.get("email")
    identifier = identity.get("id")
    if display and email:
        return f"{display} <{email}>"
    if email:
        return str(email)
    if display:
        return str(display)
    return str(identifier or "unknown")


def _short(message: str, limit: int = 160) -> str:
    collapsed = " ".join(message.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# logout
# ---------------------------------------------------------------------------


def _logout(
    args: argparse.Namespace, config: CliConfig, *, client: ApiClient | None = None
) -> int:
    if not config.api_key:
        if config.json_output:
            _emit(
                config,
                ok=True,
                data={"action": "logout", "revoked": False, "signed_out": True},
            )
        else:
            print("Not signed in; nothing to revoke.")
        return 0

    owns_client = client is None
    api = client or ApiClient(config)
    try:
        try:
            api.post(REVOKE_PATH)
        except ApiAuthError:
            # The key is already unusable, so removing the local copy cannot
            # leave a live credential behind.
            removed = clear_api_key(config)
            message = (
                "The stored key was already invalid (HTTP 401); removed it locally."
                if removed
                else "The stored key was already invalid (HTTP 401); "
                "no key was present in the config file."
            )
            if config.json_output:
                _emit(
                    config,
                    ok=True,
                    data={
                        "action": "logout",
                        "revoked": False,
                        "already_invalid": True,
                        "removed_locally": removed,
                    },
                )
            else:
                print(message)
            return 0
        except ApiError as exc:
            if exc.status_code in (404, 405):
                raise AuthError(
                    "Could not revoke the key: this server has no CLI revoke "
                    f"endpoint (POST {REVOKE_PATH} returned HTTP {exc.status_code}). "
                    "The key is still valid and was NOT removed from your config. "
                    "Revoke it in the web UI under Settings → API keys, then run "
                    "`lucent-cli auth logout` again."
                ) from exc
            raise AuthError(
                f"Could not revoke the key ({exc}). "
                "The key is still valid and was NOT removed from your config."
            ) from exc

        removed = clear_api_key(config)
        if removed:
            message = (
                "Signed out. The key was revoked on the server and removed "
                f"from {config.config_path or 'the config file'}."
            )
        else:
            message = (
                "The key was revoked on the server, but no key was stored in "
                f"{config.config_path or 'the config file'} (LUCENT_CLI_API_KEY "
                "may be set in this shell — unset it to finish signing out)."
            )
        if config.json_output:
            _emit(
                config,
                ok=True,
                data={
                    "action": "logout",
                    "revoked": True,
                    "removed_locally": removed,
                },
            )
        else:
            print(message)
        return 0
    finally:
        if owns_client:
            api.close()


#: Convenience for the entrypoint's registry.
COMMANDS = {COMMAND_NAME: run}
