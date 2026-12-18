"""``lucent-cli remote`` — manage remote execution environments.

A remote is an out-of-process executor: another Lucent deployment, a laptop,
or any machine running the shipped agent client. It never opens an inbound
port; it polls the controller and claims work pinned to it. That pull model is
why liveness matters so much here — a stopped agent does not error, it simply
stops claiming, and every task pinned to it queues in silence.

This module is the terminal counterpart of the remotes settings page:

* ``list`` — every remote with status, last-seen evidence, executor, and token
  expiry. A never-connected remote is rendered so it cannot be mistaken for a
  healthy one.
* ``status [name]`` — one remote in detail plus a plain-language staleness
  assessment and an explicit token-expiry verdict.
* ``add`` — register and show the one-time ``lr_`` agent token exactly once.
* ``use`` / ``default`` — read or set the profile's ``default_remote`` in the
  existing CLI config file, so later commands can target without a flag.
* ``remove`` — revoke (there is no DELETE; revocation is ``PATCH status``).
* ``rotate-token`` — issue a replacement token and kill the old one.
* ``requeue`` — release tasks pinned to a remote that stopped polling.
* ``bootstrap`` — provision this machine from the remote side: register or
  adopt a remote, write ``~/.lucent-remote.env`` at mode 0600, and start the
  agent or print the exact start command. Confirmed, resumable, never blind.
* ``doctor`` — per-check diagnostics with exact fixes, distinguishing a
  misconfiguration from an unreachable controller from a stopped agent.

The management writes go through ``POST``/``PATCH /api/remotes…``. A ``cli``
scoped key is confined by ``CLI_ALLOWED_ROUTES`` in ``lucent.api.deps``; if a
write comes back 403 the command says exactly which method/path the server
does not admit instead of a bare permission error, because that is a
deployment-ordering problem (the allowlist widening has not shipped yet), not
a user mistake.

The remote-agent protocol routes ``POST /api/remotes/{id}/claim`` and
``POST /api/remotes/{id}/heartbeat`` are deliberately **never** called by the
management actions here: they belong to the ``remote-agent`` credential and
admitting a human CLI key would let it impersonate an agent. ``bootstrap`` and
``doctor`` live in :mod:`lucent.cli.bootstrap`; ``doctor`` probes with the agent
token on ``GET /api/auth/verify`` rather than a heartbeat, because a heartbeat
would refresh the ``last_seen_at`` its own polling check reads.

Human output is plain text with no ANSI escapes, so redirecting it yields the
same bytes a terminal shows.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from lucent.cli import bootstrap as bootstrap_lib
from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient, ApiScopeError
from lucent.cli.config import CliConfig, ensure_config_file
from lucent.cli.errors import CliError, ConfigError

COMMAND_NAME = "remote"

REMOTES_PATH = "/api/remotes"

#: The agent client's defaults (``scripts/lucent_remote_agent.py``): it polls
#: every 15s and heartbeats every 30s, and both touch ``last_seen_at``.
POLL_SECONDS = 15
HEARTBEAT_SECONDS = 30
#: Last seen within two heartbeat windows is healthy.
RECENT_SECONDS = 2 * HEARTBEAT_SECONDS
#: Beyond five minutes nothing is renewing, so the remote is not polling.
STALE_SECONDS = 5 * 60
#: Warn before a token expires; an expired token fails every request silently.
TOKEN_WARNING_SECONDS = 7 * 24 * 60 * 60

#: The route family names shown in a 403 allowlist diagnostic.
_ROUTE_ADD = "POST /api/remotes"
_ROUTE_PATCH = "PATCH /api/remotes/{remote_id}"
_ROUTE_ROTATE = "POST /api/remotes/{remote_id}/rotate-token"
_ROUTE_REQUEUE = "POST /api/remotes/{remote_id}/requeue-tasks"

_TOP_LEVEL_KEY_RE = re.compile(r"^\s*default_remote\s*=")
_SECTION_RE = re.compile(r"^\s*\[(?!\[)(.+?)\]\s*(?:#.*)?$")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``remote`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Manage remote execution environments",
        description=(
            "Manage remote execution environments. A remote polls the "
            "controller and claims the tasks pinned to it, so a remote that "
            "stopped polling queues work silently — `remote status` says so in "
            "plain language."
        ),
    )
    actions = parser.add_subparsers(
        dest="remote_command", metavar="ACTION", required=True
    )

    list_parser = actions.add_parser(
        "list",
        help="List remotes with status, last seen, executor, and token expiry",
        description=(
            "List registered remotes. A remote that has never connected is "
            "marked NEVER CONNECTED; an expired agent token is called out "
            "prominently because it silently stops dispatch."
        ),
    )
    list_parser.add_argument(
        "--all",
        action="store_true",
        help="Include revoked remotes (they are hidden by default)",
    )

    status_parser = actions.add_parser(
        "status",
        help="Show one remote's detail and whether it is actually polling",
        description=(
            "Show one remote's detail, a plain-language staleness assessment, "
            "the token's expiry verdict, and whether it can accept work. "
            "Defaults to the profile's default remote."
        ),
    )
    status_parser.add_argument(
        "name",
        nargs="?",
        metavar="NAME",
        help="Remote name (default: the profile's default remote)",
    )

    add_parser_ = actions.add_parser(
        "add",
        help="Register a remote and show its agent token once",
        description=(
            "Register a remote and issue its agent token. The plaintext token "
            "is shown exactly once; store it on the remote machine immediately."
        ),
    )
    add_parser_.add_argument("name", metavar="NAME", help="Unique remote name")
    add_parser_.add_argument(
        "--description",
        default=None,
        metavar="TEXT",
        help="What this machine is for and how it can execute work",
    )

    use_parser = actions.add_parser(
        "use",
        help="Set the profile's default remote",
        description=(
            "Set the profile's default remote in the CLI config file so later "
            "commands can target it without repeating a name."
        ),
    )
    use_parser.add_argument("name", metavar="NAME", help="Remote name")

    default_parser = actions.add_parser(
        "default",
        help="Show or set the profile's default remote",
        description=(
            "Show the profile's default remote, or set it when a name is "
            "given. Equivalent to `remote use <name>` when setting."
        ),
    )
    default_parser.add_argument(
        "name",
        nargs="?",
        metavar="NAME",
        help="Remote name to set as the default (omit to show the current one)",
    )

    remove_parser = actions.add_parser(
        "remove",
        help="Revoke a remote and invalidate its token (confirmation required)",
        description=(
            "Revoke a remote. Its agent token is invalidated immediately, a "
            "running agent starts failing with 401, and tasks pinned to it "
            "stop being claimed. Revocation is terminal — there is no DELETE "
            "and no un-revoke. Asks for confirmation unless --yes."
        ),
    )
    remove_parser.add_argument("name", metavar="NAME", help="Remote name")
    remove_parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )

    rotate_parser = actions.add_parser(
        "rotate-token",
        help="Issue a new agent token and kill the old one",
        description=(
            "Issue a fresh agent token for a remote. The previous token is "
            "revoked immediately and the new plaintext token is shown once."
        ),
    )
    rotate_parser.add_argument("name", metavar="NAME", help="Remote name")

    requeue_parser = actions.add_parser(
        "requeue",
        help="Release tasks pinned to a stopped remote (confirmation required)",
        description=(
            "Release pending/planned tasks pinned to a remote back to local "
            "dispatch, and release anything it currently holds claimed. Use it "
            "when the remote stopped polling. Asks for confirmation unless "
            "--yes."
        ),
    )
    requeue_parser.add_argument("name", metavar="NAME", help="Remote name")
    requeue_parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )

    bootstrap_parser = actions.add_parser(
        "bootstrap",
        help="Configure this machine as a remote and write its credential file",
        description=(
            "Provision this machine as a remote. Registers a new remote with "
            "--name, or adopts an already-registered one with --remote-id and "
            "--token (that path works even when the controller is unreachable). "
            "Every action is printed and confirmed first; a second run is a "
            "no-op, and an existing credential file is never overwritten without "
            "--force. Writes ~/.lucent-remote.env at mode 0600 and either starts "
            "the agent detached (--start) or prints the exact start command."
        ),
    )
    bootstrap_parser.add_argument(
        "--name",
        metavar="NAME",
        help="Register a new remote with this unique name",
    )
    bootstrap_parser.add_argument(
        "--description",
        default=None,
        metavar="TEXT",
        help="What this machine is for (registration only)",
    )
    bootstrap_parser.add_argument(
        "--executor",
        choices=bootstrap_lib.EXECUTORS,
        default=None,
        help="How the agent executes work (default: engine)",
    )
    bootstrap_parser.add_argument(
        "--command",
        dest="executor_command",
        default=None,
        metavar="ARGV",
        help="Fixed argv for the 'command' executor (JSON list or plain string)",
    )
    bootstrap_parser.add_argument(
        "--shell",
        default=None,
        metavar="PATH",
        help="Shell binary for the 'shell' executor (default: $SHELL, then /bin/sh)",
    )
    bootstrap_parser.add_argument(
        "--home",
        default=None,
        metavar="PATH",
        help="LUCENT_REMOTE_HOME for the shell executor",
    )
    bootstrap_parser.add_argument(
        "--remote-id",
        default=None,
        metavar="UUID",
        help="Adopt this already-registered remote instead of registering one",
    )
    bootstrap_parser.add_argument(
        "--token",
        default=None,
        metavar="lr_...",
        help="Agent token for --remote-id (shown once when created or rotated)",
    )
    bootstrap_parser.add_argument(
        "--env-file",
        default=None,
        metavar="PATH",
        help="Credential file to write (default: ~/.lucent-remote.env)",
    )
    bootstrap_parser.add_argument(
        "--poll-seconds",
        type=int,
        default=bootstrap_lib.DEFAULT_POLL_SECONDS,
        metavar="N",
        help="Agent idle poll interval in seconds (default: 5)",
    )
    bootstrap_parser.add_argument(
        "--log",
        default=None,
        metavar="PATH",
        help="Agent log path when started detached (default: /tmp/lucent-remote-agent.log)",
    )
    bootstrap_parser.add_argument(
        "--start",
        action="store_true",
        help="Start the agent detached after writing the credentials",
    )
    bootstrap_parser.add_argument(
        "--insecure",
        action="store_true",
        help="Allow plain http to a non-private controller (private networks only)",
    )
    bootstrap_parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing credential file that differs",
    )
    bootstrap_parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )

    doctor_parser = actions.add_parser(
        "doctor",
        help="Diagnose this machine's remote configuration check by check",
        description=(
            "Run every local and remote check with an exact fix for each "
            "failure: credential file mode, required values, agent interpreter, "
            "agent script, executor prerequisites (including the engine stack), "
            "controller reachability, token authentication, token expiry, and "
            "whether the agent has actually polled recently. Distinguishes "
            "'misconfigured' from 'controller unreachable' from 'not polling' "
            "from 'healthy with nothing to do'."
        ),
    )
    doctor_parser.add_argument(
        "--env-file",
        default=None,
        metavar="PATH",
        help="Credential file to inspect (default: ~/.lucent-remote.env)",
    )
    doctor_parser.add_argument(
        "--insecure",
        action="store_true",
        help="Allow plain http to a non-private controller (private networks only)",
    )
    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(
    args: argparse.Namespace,
    config: CliConfig,
    *,
    client: ApiClient | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    confirm: Callable[[str], bool] | None = None,
) -> int:
    """Dispatch a ``remote`` action. Registered as ``COMMANDS['remote']``."""
    action = getattr(args, "remote_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "status":
            return _run_status(args, config, api, out)
        if action == "add":
            return _run_add(args, config, api, out)
        if action == "use":
            return _run_use(args, config, api, out)
        if action == "default":
            if getattr(args, "name", None):
                return _run_use(args, config, api, out)
            return _run_default(config, api, out)
        if action == "remove":
            return _run_remove(args, config, api, out, in_stream, confirm)
        if action == "rotate-token":
            return _run_rotate(args, config, api, out)
        if action == "requeue":
            return _run_requeue(args, config, api, out, in_stream, confirm)
        if action == "bootstrap":
            return bootstrap_lib.run_bootstrap(
                args, config, api, out, in_stream, confirm
            )
        if action == "doctor":
            return bootstrap_lib.run_doctor(args, config, out=out)
        raise CliError(
            "Choose a remote action: list, status, add, use, default, remove, "
            "rotate-token, requeue, bootstrap, or doctor.",
            exit_code=2,
            code="usage",
        )
    finally:
        if owns_client:
            api.close()


# ---------------------------------------------------------------------------
# Output and confirmation helpers
# ---------------------------------------------------------------------------


def _emit(config: CliConfig, data: Any) -> None:
    emit_json(json_envelope(command=COMMAND_NAME, ok=True, data=data))


def _note(message: str) -> None:
    print(message, file=sys.stderr)


def _payload_dict(payload: Any, what: str) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise CliError(
            f"The server returned an unexpected response for {what}: expected "
            "a JSON object.",
            code="bad_response",
        )
    return dict(payload)


def _stdin_is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _prompt_stream(config: CliConfig, out: TextIO) -> TextIO:
    return sys.stderr if config.json_output else out


def _prompt_yes_no(question: str, *, stdin: TextIO, out: TextIO) -> bool:
    out.write(question)
    out.flush()
    line = stdin.readline()
    return line.strip().lower() in ("y", "yes")


def _require_confirmation(
    question: str,
    *,
    yes: bool,
    config: CliConfig,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
    cancelled: str,
) -> None:
    if yes:
        return
    if confirm is not None:
        approved = bool(confirm(question))
    elif not _stdin_is_tty(stdin):
        raise CliError(
            "Refusing to proceed without confirmation: stdin is not a terminal. "
            "Pass --yes to confirm.",
            exit_code=2,
            code="confirmation_required",
        )
    else:
        approved = _prompt_yes_no(question, stdin=stdin, out=_prompt_stream(config, out))
    if not approved:
        raise CliError(cancelled, exit_code=1, code="cancelled")


def _server_detail(exc: ApiScopeError) -> str:
    """The server's own ``detail`` string, when the body carried one."""
    payload = getattr(exc, "payload", None)
    if isinstance(payload, Mapping):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    return ""


def _scope_gap(exc: ApiScopeError, method: str, route: str) -> CliError:
    """Turn a 403 on a management write into a named allowlist diagnostic.

    This is a deployment-ordering signal: the sibling allowlist change that
    admits remote writes may not be in the running server yet. Say which entry
    is missing instead of leaving a bare "permission denied".
    """
    return CliError(
        f"This server's `cli` key scope does not admit {method} {route}; the "
        "allowlist update may not be deployed. A CLI key is confined by "
        "CLI_ALLOWED_ROUTES in src/lucent/api/deps.py, which currently has no "
        f"entry for this write. Server said: {exc}",
        exit_code=1,
        code="scope_gap",
    )


def _write_403(exc: ApiScopeError, method: str, route: str) -> CliError:
    """Classify a management-write 403 without guessing.

    There are two unrelated reasons a write can return 403: the ``cli``
    allowlist has not been widened yet (a deployment-ordering problem) or the
    signed-in user is not an organization owner (a role problem). Naming the
    wrong one sends the user down a useless path, so distinguish on the
    server's own detail and default to the allowlist diagnosis only when the
    body does not say otherwise.
    """
    detail = _server_detail(exc)
    lowered = detail.lower()
    if "owner" in lowered and "organization" in lowered:
        return CliError(
            f"This action requires the organization owner role ({method} "
            f"{route}). The signed-in user is not an organization owner. "
            f"Server said: {detail}",
            exit_code=1,
            code="forbidden",
        )
    return _scope_gap(exc, method, route)


# ---------------------------------------------------------------------------
# Remote decoding
# ---------------------------------------------------------------------------


def _capabilities(remote: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a remote's ``capabilities`` (asyncpg may hand back JSON text)."""
    value = remote.get("capabilities")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _executor(caps: Mapping[str, Any]) -> str | None:
    executor = caps.get("executor")
    if isinstance(executor, str) and executor.strip():
        return executor.strip()
    executors = caps.get("executors")
    if isinstance(executors, list) and executors:
        return ", ".join(str(item) for item in executors if item)
    return None


def _capabilities_text(caps: Mapping[str, Any]) -> str:
    if not caps:
        return "none reported"
    bits: list[str] = []
    executor = caps.get("executor")
    if isinstance(executor, str) and executor.strip():
        bits.append(f"executor {executor.strip()}")
    executors = caps.get("executors")
    if isinstance(executors, list) and executors:
        bits.append("executors " + ", ".join(str(item) for item in executors if item))
    extra = sorted(
        str(key) for key in caps if key not in ("executor", "executors")
    )
    if extra:
        bits.append("+ " + ", ".join(extra))
    return " · ".join(bits) or "none reported"


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _parse_iso(value: Any) -> datetime | None:
    text = _iso(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _never_seen(remote: Mapping[str, Any]) -> bool:
    return bool(remote.get("never_seen")) or not remote.get("last_seen_at")


def _token_info(remote: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the token summary from either API shape.

    The REST endpoints return the key summary under ``token`` as an object
    (``expires_at``/``last_used_at``/``use_count``); the normalized tool
    listing flattens it to ``token_expires_at``. Accept both.
    """
    if remote.get("token_expires_at") is not None:
        return {"expires_at": remote.get("token_expires_at")}
    token = remote.get("token")
    return dict(token) if isinstance(token, Mapping) else None


def _token_expires_at(remote: Mapping[str, Any]) -> str | None:
    info = _token_info(remote)
    return _iso((info or {}).get("expires_at"))


def _normalize(remote: Mapping[str, Any]) -> dict[str, Any]:
    """The stable row shape shared by human rendering and ``--json``.

    Any token material is deliberately dropped: this is metadata only.
    """
    caps = _capabilities(remote)
    status = str(remote.get("status") or "unknown")
    return {
        "id": str(remote.get("id") or ""),
        "name": str(remote.get("name") or ""),
        "description": str(remote.get("description") or ""),
        "status": status,
        "capabilities": caps,
        "executor": _executor(caps),
        "last_seen_at": _iso(remote.get("last_seen_at")),
        "never_seen": _never_seen(remote),
        "token_expires_at": _token_expires_at(remote),
        "targetable": status == "active",
    }


def _human_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} second" + ("" if total == 1 else "s")
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hour" + ("" if hours == 1 else "s")
    days = hours // 24
    return f"{days} day" + ("" if days == 1 else "s")


def _format_timestamp(value: Any) -> str | None:
    parsed = _parse_iso(value)
    if parsed is None:
        return _iso(value)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _last_seen_age(remote: Mapping[str, Any]) -> float | None:
    parsed = _parse_iso(remote.get("last_seen_at"))
    if parsed is None:
        return None
    return (_now() - parsed).total_seconds()


def _last_seen_short(remote: Mapping[str, Any]) -> str:
    if _never_seen(remote):
        return "NEVER CONNECTED"
    age = _last_seen_age(remote)
    if age is None:
        return "unknown"
    return f"last polled {_human_duration(age)} ago"


def _last_seen_sentence(remote: Mapping[str, Any]) -> str:
    if _never_seen(remote):
        return (
            "Never connected — this remote has never polled. Tasks pinned to it "
            "will queue until an agent starts with its token."
        )
    age = _last_seen_age(remote)
    stamp = _format_timestamp(remote.get("last_seen_at"))
    if age is None:
        return f"Last seen at {stamp or 'an unparseable timestamp'}."
    status = str(remote.get("status") or "")
    if status == "revoked":
        return (
            f"Revoked — it last polled {_human_duration(age)} ago ({stamp}), but "
            "revocation is terminal: it cannot poll or claim work again."
        )
    if status == "disabled":
        return (
            f"Disabled — it last polled {_human_duration(age)} ago ({stamp}) and "
            "still cannot claim tasks while disabled; pinned work will queue."
        )
    if age <= RECENT_SECONDS:
        return (
            f"Healthy — last polled {_human_duration(age)} ago ({stamp}). The "
            f"agent polls every {POLL_SECONDS}s and heartbeats every "
            f"{HEARTBEAT_SECONDS}s."
        )
    if age <= STALE_SECONDS:
        return (
            f"Slowing — last polled {_human_duration(age)} ago ({stamp}), but a "
            f"healthy agent touches the server every {HEARTBEAT_SECONDS}s. Check "
            "that the agent process is still running and can reach this server."
        )
    return (
        f"Not polling — last seen {_human_duration(age)} ago ({stamp}). The "
        "agent is down or cannot reach this server, so tasks pinned to this "
        "remote are queuing with nothing to claim them."
    )


def _token_state(remote: Mapping[str, Any]) -> dict[str, Any]:
    """Describe the agent token's expiry in one prominent verdict."""
    info = _token_info(remote)
    if not info:
        return {
            "expires_at": None,
            "expired": False,
            "expiring_soon": False,
            "days_left": None,
            "text": "no active token (rotated away or never issued)",
            "warning": None,
        }
    expires_at = _iso(info.get("expires_at"))
    if expires_at is None:
        return {
            "expires_at": None,
            "expired": False,
            "expiring_soon": False,
            "days_left": None,
            "text": "no expiry set (the token does not expire)",
            "warning": None,
        }
    parsed = _parse_iso(expires_at)
    stamp = _format_timestamp(expires_at) or expires_at
    if parsed is None:
        return {
            "expires_at": expires_at,
            "expired": False,
            "expiring_soon": False,
            "days_left": None,
            "text": f"expires {stamp} (unparseable timestamp)",
            "warning": None,
        }
    remaining = (parsed - _now()).total_seconds()
    if remaining <= 0:
        return {
            "expires_at": expires_at,
            "expired": True,
            "expiring_soon": False,
            "days_left": int(remaining // 86400),
            "text": f"EXPIRED {stamp} ({_human_duration(-remaining)} ago)",
            "warning": (
                "The agent token expired. An expired token cannot authenticate, "
                "so dispatch to this remote is stopped silently until a new one "
                "is issued."
            ),
        }
    days_left = int(remaining // 86400)
    expiring_soon = remaining <= TOKEN_WARNING_SECONDS
    return {
        "expires_at": expires_at,
        "expired": False,
        "expiring_soon": expiring_soon,
        "days_left": days_left,
        "text": f"expires {stamp} (in {_human_duration(remaining)})",
        "warning": (
            "The agent token expires soon. When it does, this remote stops "
            "authenticating and dispatch fails silently."
            if expiring_soon
            else None
        ),
    }


# ---------------------------------------------------------------------------
# Server helpers
# ---------------------------------------------------------------------------


def _list_remotes(
    api: ApiClient, *, include_revoked: bool = False
) -> list[dict[str, Any]]:
    params = {"include_revoked": "true"} if include_revoked else None
    payload = _payload_dict(api.get(REMOTES_PATH, params=params), "remote list")
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _available_names(remotes: list[dict[str, Any]]) -> str:
    names = sorted(str(item.get("name")) for item in remotes if item.get("name"))
    if not names:
        return "none are registered"
    shown = ", ".join(names[:10])
    if len(names) > 10:
        shown += f", … ({len(names) - 10} more)"
    return f"available: {shown}"


def _resolve_remote(
    api: ApiClient, name: str, *, include_revoked: bool = True
) -> dict[str, Any]:
    """Find one remote by name, with a precise error when it is ambiguous."""
    wanted = str(name).strip()
    if not wanted:
        raise CliError(
            "A remote name is required.", exit_code=2, code="usage"
        )
    remotes = _list_remotes(api, include_revoked=include_revoked)

    exact = [item for item in remotes if str(item.get("name")) == wanted]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:  # pragma: no cover - names are unique per organization
        raise CliError(
            f"More than one remote is named {wanted!r}; use the remote id "
            "instead.",
            code="ambiguous_remote",
        )

    folded = [
        item for item in remotes if str(item.get("name", "")).casefold() == wanted.casefold()
    ]
    if len(folded) == 1:
        return folded[0]
    if len(folded) > 1:
        raise CliError(
            f"More than one remote matches {wanted!r} case-insensitively; use "
            "the exact name.",
            code="ambiguous_remote",
        )
    raise CliError(
        f"No remote named {wanted!r} on this server ({_available_names(remotes)}). "
        "Run `lucent-cli remote list` to see them.",
        code="remote_not_found",
    )


def _remote_ref(remote: Mapping[str, Any]) -> dict[str, Any]:
    """A small identity payload for write confirmations and JSON output."""
    return {
        "id": str(remote.get("id") or ""),
        "name": str(remote.get("name") or ""),
        "status": str(remote.get("status") or ""),
    }


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    remotes = _list_remotes(api, include_revoked=bool(getattr(args, "all", False)))
    normalized = [_normalize(item) for item in remotes]

    if config.json_output:
        _emit(
            config,
            {
                "action": "list",
                "items": normalized,
                "total_count": len(normalized),
                "include_revoked": bool(getattr(args, "all", False)),
            },
        )
        return 0

    if not normalized:
        out.write(f"No remote instances are registered on {config.host}.\n\n")
        out.write("Register one (it prints a one-time agent token):\n")
        out.write('  lucent-cli remote add <name> --description "what this machine is for"\n\n')
        out.write(
            "Then run the remote agent on that machine with the token. The "
            "remote appears here again once it polls.\n"
        )
        return 0

    expired: list[str] = []
    expiring: list[str] = []
    for index, remote in enumerate(normalized):
        if index:
            out.write("\n")
        name = remote["name"] or "(unnamed)"
        out.write(
            f"{name}  ({remote['id'][:8] or 'no-id'})  {remote['status']}"
            f"{'' if remote['targetable'] else ' (not targetable)'}\n"
        )
        out.write(f"  last seen: {_last_seen_short(remote)}\n")
        executor = remote["executor"] or "unknown"
        out.write(f"  executor:  {executor}\n")
        out.write(f"  caps:      {_capabilities_text(remote['capabilities'])}\n")

        token = _token_state(remote)
        label = "token:     "
        out.write(f"  {label}{token['text']}\n")
        if token["expired"]:
            expired.append(name)
            out.write(
                "             *** expired tokens stop dispatch silently — "
                "rotate it ***\n"
            )
        elif token["expiring_soon"]:
            expiring.append(name)
        if remote["description"]:
            out.write(f"  about:     {remote['description']}\n")

    if expired:
        out.write(
            "\nWARNING: the agent token is EXPIRED for: "
            + ", ".join(expired)
            + "\n"
        )
        out.write(
            "An expired token cannot authenticate, so dispatch to those remotes "
            "is stopped until you issue a new one:\n"
        )
        for name in expired:
            out.write(f"  lucent-cli remote rotate-token {name}\n")
    if expiring:
        out.write(
            "\nWARNING: the agent token expires within 7 days for: "
            + ", ".join(expiring)
            + "\n"
        )
        out.write("Rotate ahead of time to avoid a silent dispatch stop.\n")
    return 0


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _run_status(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    name = getattr(args, "name", None)
    if not name:
        name = config.default_remote
        if not name:
            raise CliError(
                "No remote name given and no default remote is configured. "
                "Pass a name (`lucent-cli remote status <name>`) or set one "
                "(`lucent-cli remote use <name>`).",
                exit_code=2,
                code="usage",
            )

    remote = _normalize(_resolve_remote(api, name))
    assessment = _last_seen_sentence(remote)
    token = _token_state(remote)

    if config.json_output:
        _emit(
            config,
            {
                "action": "status",
                "remote": remote,
                "assessment": assessment,
                "token": token,
            },
        )
        return 0

    out.write(f"Remote: {remote['name']}\n")
    out.write(f"  id:           {remote['id']}\n")
    out.write(f"  status:       {remote['status']}")
    out.write(" (targetable)\n" if remote["targetable"] else " (not targetable)\n")
    if remote["description"]:
        out.write(f"  description:  {remote['description']}\n")
    executor = remote["executor"] or "unknown"
    out.write(f"  executor:     {executor}\n")
    out.write(f"  capabilities: {_capabilities_text(remote['capabilities'])}\n")

    last_seen = _format_timestamp(remote["last_seen_at"])
    if remote["never_seen"]:
        out.write("  last seen:    NEVER CONNECTED\n")
    else:
        out.write(f"  last seen:    {last_seen or 'unknown'}\n")
    out.write(f"  assessment:   {assessment}\n")
    out.write(f"  token:        {token['text']}\n")
    if token["warning"]:
        out.write(f"  WARNING:      {token['warning']}\n")
        if token["expired"]:
            out.write(
                f"                Run `lucent-cli remote rotate-token "
                f"{remote['name']}` now.\n"
            )

    # The API exposes no route that lists tasks pinned to a remote, so say so
    # rather than implying an empty pin set or inventing a client-side scan.
    out.write(
        "  pinned tasks: not exposed by this server (no API route lists tasks "
        "by remote target)\n"
    )
    return 0


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


def _run_add(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    name = str(getattr(args, "name", "") or "").strip()
    if not name:
        raise CliError(
            "A remote name is required.", exit_code=2, code="usage"
        )

    body: dict[str, Any] = {"name": name}
    description = getattr(args, "description", None)
    if description:
        body["description"] = description

    try:
        payload = api.post(REMOTES_PATH, json=body)
    except ApiScopeError as exc:
        raise _write_403(exc, "POST", REMOTES_PATH) from exc

    created = _payload_dict(payload, "remote registration")
    remote = _normalize(created)
    token = created.get("token")
    token_text = token if isinstance(token, str) and token.strip() else None

    if token_text is None:
        raise CliError(
            f"Remote {name!r} was registered on the server, but no plaintext "
            f"agent token was returned (id {remote['id']}). Issue one with "
            f"`lucent-cli remote rotate-token {name}`.",
            code="token_missing",
        )

    data = {
        "action": "add",
        "remote": remote,
        "token_issued": True,
        "token_shown": False,
    }
    if config.json_output:
        _emit(config, data)
        _note(
            "A one-time agent token was issued but is deliberately omitted from "
            "--json output. Run `lucent-cli remote rotate-token "
            f"{remote['name']}` without --json to obtain a fresh token."
        )
        return 0

    out.write(
        f"Registered remote {remote['name']!r} (id {remote['id']}).\n\n"
    )
    out.write("AGENT TOKEN (shown once — copy it now):\n")
    out.write(f"  {token_text}\n\n")
    out.write(
        "This token will NEVER be shown again. Store it in the remote agent's "
        "configuration on that machine; anyone holding it can claim and run "
        "work targeted at this remote.\n"
    )
    out.write(
        f"If it is lost, issue a replacement with: "
        f"lucent-cli remote rotate-token {remote['name']}\n"
    )
    return 0


# ---------------------------------------------------------------------------
# use / default
# ---------------------------------------------------------------------------


def _run_use(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    name = str(getattr(args, "name", "") or "").strip()
    remote = _resolve_remote(api, name, include_revoked=True)
    status = str(remote.get("status") or "")
    if status == "revoked":
        raise CliError(
            f"Remote {remote.get('name')!r} is revoked and cannot be targeted. "
            "Register a new remote instead.",
            code="remote_revoked",
        )

    path = _write_default_remote(config, str(remote.get("name")))
    warning = None
    if status == "disabled":
        warning = (
            f"Remote {remote.get('name')!r} is disabled: it is now the default, "
            "but tasks pinned to it cannot be claimed until it is re-enabled."
        )
    env_override = os.environ.get("LUCENT_CLI_DEFAULT_REMOTE")
    if env_override:
        warning = (
            (warning + " " if warning else "")
            + "LUCENT_CLI_DEFAULT_REMOTE is set in this shell and takes "
            f"precedence over the file ({env_override!r})."
        )

    if config.json_output:
        _emit(
            config,
            {
                "action": "use",
                "default_remote": str(remote.get("name")),
                "remote": _remote_ref(remote),
                "profile": config.profile,
                "config_path": str(path),
                "warning": warning,
            },
        )
        if warning:
            _note(warning)
        return 0

    profile_label = config.profile if config.profile else "flat (no profile)"
    out.write(
        f"Default remote for profile {profile_label!r} set to "
        f"{remote.get('name')!r} (id {remote.get('id')}) in {path}.\n"
    )
    if warning:
        out.write(f"Note: {warning}\n")
    return 0


def _run_default(config: CliConfig, api: ApiClient, out: TextIO) -> int:
    configured = config.default_remote
    path = config.config_path
    if not configured:
        if config.json_output:
            _emit(
                config,
                {
                    "action": "default",
                    "default_remote": None,
                    "profile": config.profile,
                    "config_path": str(path) if path is not None else None,
                    "remote": None,
                    "resolved": False,
                },
            )
        else:
            profile_label = config.profile if config.profile else "flat (no profile)"
            out.write(f"No default remote is set for profile {profile_label!r}.\n")
            out.write("Set one with: lucent-cli remote use <name>\n")
        return 0

    resolved: dict[str, Any] | None = None
    error: str | None = None
    try:
        resolved = _normalize(_resolve_remote(api, configured))
    except CliError as exc:
        error = str(exc)

    if config.json_output:
        _emit(
            config,
            {
                "action": "default",
                "default_remote": configured,
                "profile": config.profile,
                "config_path": str(path) if path is not None else None,
                "remote": resolved,
                "resolved": resolved is not None,
                "error": error,
            },
        )
        return 0

    profile_label = config.profile if config.profile else "flat (no profile)"
    out.write(f"Default remote: {configured} (profile {profile_label!r})\n")
    if resolved is not None:
        out.write(
            f"  id:     {resolved['id']}\n"
            f"  status: {resolved['status']}"
            f"{' (targetable)' if resolved['targetable'] else ' (not targetable)'}\n"
            f"  seen:   {_last_seen_short(resolved)}\n"
        )
    else:
        out.write(f"  unresolved: {error}\n")
    if path is not None:
        out.write(f"  config: {path}\n")
    return 0


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_key(name: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return name
    return json.dumps(name, ensure_ascii=False)


def _is_section_header(line: str) -> bool:
    return _SECTION_RE.match(line) is not None


def _split_toml_key(key: str) -> list[str]:
    parts: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    for char in key:
        if quote is not None:
            buffer.append(char)
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            buffer.append(char)
        elif char == ".":
            parts.append("".join(buffer).strip())
            buffer = []
        else:
            buffer.append(char)
    parts.append("".join(buffer).strip())
    return parts


def _unquote_key(part: str) -> str:
    if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
        inner = part[1:-1]
        if part[0] == '"':
            try:
                return json.loads(part)
            except ValueError:
                return inner
        return inner
    return part


def _header_profile(line: str) -> str | None:
    match = _SECTION_RE.match(line)
    if not match:
        return None
    parts = _split_toml_key(match.group(1).strip())
    if len(parts) != 2 or _unquote_key(parts[0]) != "profiles":
        return None
    return _unquote_key(parts[1])


def _trailing_comment(line: str) -> str:
    """The ``# …`` comment on an assignment line, if it has one.

    Preserved when the assignment is replaced: the line is the user's, and
    silently dropping a note next to a credential setting is a poor trade for
    a one-line edit.
    """
    quote: str | None = None
    for index, char in enumerate(line):
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#":
            return line[index:].rstrip("\n")
    return ""


def _replacement_line(original: str, assignment: str) -> str:
    comment = _trailing_comment(original)
    return assignment + (f"  {comment}" if comment else "") + "\n"


def _upsert_top_level(
    lines: list[str], assignment: str
) -> list[str]:
    first_section = next(
        (index for index, line in enumerate(lines) if _is_section_header(line)),
        len(lines),
    )
    matches = [
        index
        for index in range(first_section)
        if _TOP_LEVEL_KEY_RE.match(lines[index])
    ]
    if matches:
        lines[matches[0]] = _replacement_line(lines[matches[0]], assignment)
        for index in reversed(matches[1:]):
            del lines[index]
        return lines

    insert_at = first_section
    if insert_at < len(lines) and insert_at > 0 and lines[insert_at - 1].strip():
        lines.insert(insert_at, "\n")
        insert_at += 1
    lines.insert(insert_at, assignment + "\n")
    return lines


def _upsert_profile(
    lines: list[str], profile: str, assignment: str
) -> list[str]:
    header_index = next(
        (
            index
            for index, line in enumerate(lines)
            if _header_profile(line) == profile
        ),
        None,
    )
    if header_index is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.append(f"[profiles.{_toml_key(profile)}]\n")
        lines.append(assignment + "\n")
        return lines

    section_end = len(lines)
    for index in range(header_index + 1, len(lines)):
        if _is_section_header(lines[index]):
            section_end = index
            break

    matches = [
        index
        for index in range(header_index + 1, section_end)
        if _TOP_LEVEL_KEY_RE.match(lines[index])
    ]
    if matches:
        lines[matches[0]] = _replacement_line(lines[matches[0]], assignment)
        for index in reversed(matches[1:]):
            del lines[index]
    else:
        lines.insert(header_index + 1, assignment + "\n")
    return lines


def _upsert_default_remote(text: str, profile: str | None, name: str) -> str:
    """Write ``default_remote`` into the selected profile's table.

    Comments and unrelated keys are preserved; only the one assignment is
    replaced or inserted. This deliberately does not round-trip through a TOML
    serializer, which would discard the file's comments and ordering.
    """
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    assignment = f"default_remote = {_toml_string(name)}"
    if profile is None:
        lines = _upsert_top_level(lines, assignment)
    else:
        lines = _upsert_profile(lines, profile, assignment)
    return "".join(lines)


def _atomic_write_config(path: Path, text: str) -> None:
    directory = path.parent
    try:
        fd, temporary = tempfile.mkstemp(
            dir=str(directory), prefix=f".{path.name}.", suffix=".tmp"
        )
    except OSError as exc:
        raise ConfigError(f"Cannot write config file {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        # The credential file must stay owner-only regardless of the old mode.
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise ConfigError(f"Cannot write config file {path}: {exc}") from exc


def _write_default_remote(config: CliConfig, name: str) -> Path:
    path = Path(config.config_path) if config.config_path is not None else None
    if path is None:
        raise ConfigError("No CLI config path is available; set --profile or HOME.")
    if path.is_symlink():
        raise ConfigError(f"Refusing to use symlinked config file {path}")
    ensure_config_file(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from exc
    updated = _upsert_default_remote(text, config.profile, name)
    _atomic_write_config(path, updated)
    return path


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


def _run_remove(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    remote = _resolve_remote(api, str(getattr(args, "name", "") or ""))
    name = str(remote.get("name") or "")
    if str(remote.get("status") or "") == "revoked":
        if config.json_output:
            _emit(
                config,
                {
                    "action": "remove",
                    "remote": _remote_ref(remote),
                    "revoked": True,
                    "already_revoked": True,
                },
            )
        else:
            out.write(f"Remote {name!r} is already revoked; nothing to do.\n")
        return 0

    question = (
        f"Revoke remote {name!r} (id {str(remote.get('id'))[:8]})?\n"
        "  - Its agent token is invalidated immediately, so a running agent on\n"
        "    that machine will start failing with 401 on its next poll.\n"
        "  - Tasks pinned to it will no longer be claimed.\n"
        "  - Revocation is terminal: there is no un-revoke and no DELETE; you\n"
        "    must register a new remote to replace it.\n"
        "Continue? [y/N] "
    )
    _require_confirmation(
        question,
        yes=bool(getattr(args, "yes", False)),
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled=f"Left remote {name!r} untouched.",
    )

    path = f"{REMOTES_PATH}/{remote.get('id')}"
    try:
        updated = api.patch(path, json={"status": "revoked"})
    except ApiScopeError as exc:
        raise _write_403(exc, "PATCH", _ROUTE_PATCH) from exc
    result = updated if isinstance(updated, Mapping) else remote

    if config.json_output:
        _emit(
            config,
            {
                "action": "remove",
                "remote": _remote_ref(result),
                "revoked": True,
                "already_revoked": False,
            },
        )
        return 0

    out.write(f"Revoked remote {name!r} (id {remote.get('id')}).\n")
    out.write(
        "Its agent token is now invalid: a running agent will fail with 401 on "
        "its next poll. Tasks pinned to it will no longer be claimed.\n"
    )
    out.write(
        f"Release anything already pinned with: lucent-cli remote requeue {name}\n"
    )
    return 0


# ---------------------------------------------------------------------------
# rotate-token
# ---------------------------------------------------------------------------


def _run_rotate(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    remote = _resolve_remote(api, str(getattr(args, "name", "") or ""))
    name = str(remote.get("name") or "")
    if str(remote.get("status") or "") == "revoked":
        raise CliError(
            f"Remote {name!r} is revoked; a revoked remote cannot be issued a "
            "token. Register a new remote instead.",
            code="remote_revoked",
        )

    path = f"{REMOTES_PATH}/{remote.get('id')}/rotate-token"
    try:
        payload = api.post(path, json={})
    except ApiScopeError as exc:
        raise _write_403(exc, "POST", _ROUTE_ROTATE) from exc
    result = _payload_dict(payload, "token rotation")
    token = result.get("token")
    token_text = token if isinstance(token, str) and token.strip() else None
    if token_text is None:
        raise CliError(
            f"The server rotated the token for {name!r} but did not return the "
            "new plaintext value. Rotate again; the previous token is already "
            "dead.",
            code="token_missing",
        )

    if config.json_output:
        _emit(
            config,
            {
                "action": "rotate-token",
                "remote": _remote_ref(remote),
                "token_issued": True,
                "token_shown": False,
                "previous_token_revoked": True,
            },
        )
        _note(
            "A new agent token was issued but is deliberately omitted from "
            "--json output. Rotate again without --json to obtain a fresh "
            "token; the previous token is already dead."
        )
        return 0

    out.write(
        f"Rotated the agent token for {name!r} (id {remote.get('id')}).\n\n"
    )
    out.write("NEW AGENT TOKEN (shown once — copy it now):\n")
    out.write(f"  {token_text}\n\n")
    out.write(
        "The previous token is now DEAD: any agent still using it will start "
        "failing with 401. Update the remote agent's configuration on that "
        "machine and restart it.\n"
    )
    out.write(
        "This new token will NEVER be shown again; rotate again if it is lost.\n"
    )
    return 0


# ---------------------------------------------------------------------------
# requeue
# ---------------------------------------------------------------------------


def _run_requeue(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    remote = _resolve_remote(api, str(getattr(args, "name", "") or ""))
    name = str(remote.get("name") or "")

    question = (
        f"Requeue tasks pinned to remote {name!r} "
        f"(id {str(remote.get('id'))[:8]})?\n"
        "  - Pending and planned tasks pinned to it are released to local\n"
        "    dispatch and their remote pin is cleared.\n"
        "  - Tasks it currently holds claimed are released and may run again\n"
        "    elsewhere.\n"
        "  - Work already executing on the remote may be duplicated.\n"
        "Continue? [y/N] "
    )
    _require_confirmation(
        question,
        yes=bool(getattr(args, "yes", False)),
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled=f"Left work pinned to {name!r} untouched.",
    )

    path = f"{REMOTES_PATH}/{remote.get('id')}/requeue-tasks"
    try:
        payload = api.post(path, json={})
    except ApiScopeError as exc:
        raise _write_403(exc, "POST", _ROUTE_REQUEUE) from exc
    result = _payload_dict(payload, "task requeue")
    requeued = _as_int(result.get("requeued"))
    released_claims = _as_int(result.get("released_claims"))

    if config.json_output:
        _emit(
            config,
            {
                "action": "requeue",
                "remote": _remote_ref(remote),
                "requeued": requeued,
                "released_claims": released_claims,
            },
        )
        return 0

    if requeued == 0 and released_claims == 0:
        out.write(f"No tasks needed requeuing for remote {name!r}.\n")
        return 0
    out.write(f"Requeued work pinned to {name!r}.\n")
    out.write(f"  tasks released to local dispatch: {requeued}\n")
    out.write(f"  claimed tasks released:          {released_claims}\n")
    return 0


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


#: Convenience for the entrypoint's registry.
COMMANDS = {COMMAND_NAME: run}
