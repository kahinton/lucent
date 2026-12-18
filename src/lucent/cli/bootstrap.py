"""Provision and diagnose this machine as a Lucent remote.

``lucent-cli remote bootstrap`` and ``lucent-cli remote doctor`` live in
``lucent.cli.commands.remote`` (so the command surface stays one group) but the
work is here: this module is a library, not a command module. Putting it under
``commands/`` would make ``main.py``'s discovery register a second, bogus
top-level ``bootstrap`` group, because discovery keys on the module name.

Bootstrap is deliberately *not* a curl-pipe-bash installer. It prints every
action it intends to take, asks for confirmation, and is resumable:

* it never installs a package or modifies anything outside the credential file
  and the local state file;
* a second run that finds a complete, working configuration is a no-op;
* a registration that already happened is reported instead of repeated —
  a remote with that name is never registered twice;
* every step reads its own preconditions from disk before doing anything, so a
  half-failure resumes rather than starting from zero.

The credential file is ``~/.lucent-remote.env`` (mode 0600), the same plain env
file the shipped wrapper ``scripts/start_remote_agent.sh`` sources — the agent
itself reads ``LUCENT_*`` from its environment and accepts ``--token`` only on
the command line, which is exactly what bootstrap must avoid. Secrets are
written only to that file: never to output, never to the state file, never to
another process's argument vector.

Two honest limits are reported rather than papered over:

* The repository ships a foreground / ``nohup --detach`` wrapper, and the wheel
  installs the ``lucent-remote-agent`` console script for hosts without a
  checkout. There is no launchd plist, systemd unit, or Task Scheduler
  registration, so bootstrap can start the agent detached but cannot make it
  survive a reboot.
* The wheel bundles ``lucent_remote_agent.py`` (and its shell wrapper) as
  package data under ``lucent/_shipped/``, so a host that only ran
  ``pip install lucent`` can be provisioned without a checkout. A checkout is
  still preferred when present, and a host where neither exists gets a clear
  refusal instead of a config that could never run.

``doctor`` distinguishes four states, because three of them need different
fixes and collapsing them is how a user ends up rotating a healthy token:

* ``misconfigured`` — a local check failed (file mode, env values, interpreter,
  agent script, executor prerequisites, token rejected);
* ``unreachable`` — every local check passed but the controller did not answer;
* ``not_polling`` — configuration and token are correct but nothing is claiming
  work (the agent is stopped or crash-looping);
* ``healthy_idle`` — connected and healthy, with nothing to do.

The auth probe is ``GET /api/auth/verify``, not a heartbeat. A heartbeat would
authenticate too, but it refreshes ``last_seen_at`` — the very evidence the
polling check reads — so a diagnostic run would make the next run look healthy.
A valid ``lr_`` key gets a 403 from the remote-agent allowlist on that route
(the route is outside it); authentication happens first, so 403 means "this key
is real" and 401 means "invalid, expired, or revoked". That probe cannot prove
the key is bound to the remote id in the path; only claim/heartbeat does, and
the agent's own first heartbeat is the authoritative test.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import (
    ApiAuthError,
    ApiClient,
    ApiConnectionError,
    ApiError,
    ApiScopeError,
)
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "remote"

#: The agent wrapper and the docs use this exact path; honour the same override.
ENV_FILE_NAME = ".lucent-remote.env"
ENV_PATH_ENV = "LUCENT_REMOTE_ENV"
STATE_FILE_NAME = ".lucent-remote.bootstrap.json"

#: The agent supports Python 3.9+ (stdlib only); Lucent itself needs newer, but
#: the requirement here is what will *run the agent*.
MIN_PYTHON = (3, 9)

EXECUTORS = ("command", "noop", "shell", "engine")
TOKEN_PREFIX = "lr_"
ENV_MODE = 0o600

#: Canonical order in the generated file; unknown keys are appended sorted.
ENV_ORDER = (
    "LUCENT_CONTROLLER_URL",
    "LUCENT_REMOTE_ID",
    "LUCENT_REMOTE_TOKEN",
    "LUCENT_REMOTE_EXECUTOR",
    "LUCENT_REMOTE_SHELL",
    "LUCENT_REMOTE_COMMAND",
    "LUCENT_REMOTE_HOME",
    "LUCENT_REMOTE_POLL_SECONDS",
    "LUCENT_REMOTE_LOG",
)

DEFAULT_POLL_SECONDS = 5
DEFAULT_LOG_PATH = "/tmp/lucent-remote-agent.log"

#: ``GET /api/auth/verify`` is registered in every mode and is cheap.
VERIFY_PATH = "/api/auth/verify"
HEALTH_PATH = "/api/health"
REMOTES_PATH = "/api/remotes"
ENGINE_IMPORT_TARGET = "lucent.llm.remote_session"

#: The agent polls every 15s and heartbeats every 30s by default; a doctor probe
#: is not a heartbeat, so "recent" here means another process touched the row.
RECENT_SECONDS = 60
STALE_SECONDS = 5 * 60
TOKEN_WARNING_SECONDS = 7 * 24 * 60 * 60
DOCTOR_TIMEOUT_SECONDS = 5.0

STATE_VERSION = 1

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SAFE_ENV_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")
_LOOPBACK_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
)


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _home(env: Mapping[str, str]) -> Path:
    home = _clean(env.get("HOME"))
    return Path(home).expanduser() if home else Path.home()


def env_file_path(
    env: Mapping[str, str] | None = None, override: str | Path | None = None
) -> Path:
    """The credential file path: flag, then ``LUCENT_REMOTE_ENV``, then the default."""
    source = os.environ if env is None else env
    chosen = _clean(override) or _clean(source.get(ENV_PATH_ENV))
    if chosen:
        return Path(chosen).expanduser()
    return _home(source) / ENV_FILE_NAME


def state_file_path(env: Mapping[str, str] | None = None) -> Path:
    """Where completed bootstrap steps are recorded (never a secret)."""
    source = os.environ if env is None else env
    return _home(source) / STATE_FILE_NAME


def _stdin_is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _prompt_yes_no(question: str, *, stdin: TextIO, out: TextIO) -> bool:
    out.write(question)
    out.flush()
    try:
        line = stdin.readline()
    except (OSError, ValueError):
        return False
    return line.strip().lower() in ("y", "yes")


def _confirm_plan(
    question: str,
    plan: Sequence[str],
    *,
    yes: bool,
    config: CliConfig,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> None:
    """Show every intended action, then require an explicit yes.

    The plan is printed even with ``--yes`` so the action is always inspectable.
    In ``--json`` mode the plan and prompt go to stderr, keeping stdout one
    JSON document.
    """
    prompt_stream = sys.stderr if config.json_output else out
    for index, line in enumerate(plan, start=1):
        prompt_stream.write(f"  {index}. {line}\n")
    prompt_stream.flush()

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
        approved = _prompt_yes_no(
            f"{question}? [y/N] ", stdin=stdin, out=prompt_stream
        )
    if not approved:
        raise CliError(
            "Bootstrap cancelled; nothing was changed.",
            exit_code=1,
            code="cancelled",
        )


def _emit(config: CliConfig, data: Any) -> None:
    emit_json(json_envelope(command=COMMAND_NAME, ok=True, data=data))


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _human_age(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} second" + ("" if total == 1 else "s")
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour" + ("" if hours == 1 else "s")
    days = hours // 24
    return f"{days} day" + ("" if days == 1 else "s")


# ---------------------------------------------------------------------------
# URL, token, and id validation (mirrors the shipped agent's rules)
# ---------------------------------------------------------------------------


def _is_private_host(host: str) -> bool:
    """Whether plain http to *host* is acceptable without --insecure.

    Mirrors ``_is_loopback_host`` in ``scripts/lucent_remote_agent.py``: loopback,
    RFC1918, and single-label development aliases. The point is to refuse
    sending an agent token over cleartext to a real public host.
    """
    lowered = str(host or "").strip().lower()
    if not lowered:
        return False
    if lowered in _LOOPBACK_HOSTS or lowered.endswith(".localhost"):
        return True
    if re.fullmatch(r"127(?:\.\d{1,3}){3}", lowered):
        return True
    if re.fullmatch(r"10(?:\.\d{1,3}){3}", lowered):
        return True
    if re.fullmatch(r"192\.168(?:\.\d{1,3}){2}", lowered):
        return True
    match = re.fullmatch(r"172\.(\d{1,3})(?:\.\d{1,3}){2}", lowered)
    if match and 16 <= int(match.group(1)) <= 31:
        return True
    # A single-label name is a dev alias (e.g. ``http://test``), not a public host.
    return "." not in lowered


def validate_controller_url(url: str, *, insecure: bool = False) -> str:
    """Validate a controller URL, refusing cleartext to a public host."""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise CliError(
            f"The controller URL must use http or https, got {parsed.scheme!r}.",
            code="bad_controller_url",
        )
    if not parsed.hostname:
        raise CliError(
            "The controller URL is missing a hostname.",
            code="bad_controller_url",
        )
    if parsed.username or parsed.password:
        raise CliError(
            "Credentials must not be embedded in the controller URL; the agent "
            "token belongs in the credential file.",
            code="bad_controller_url",
        )
    if parsed.scheme == "http" and not insecure and not _is_private_host(parsed.hostname):
        raise CliError(
            f"Refusing to send a remote token over plain http to "
            f"{parsed.hostname!r}. Use https, or pass --insecure for a trusted "
            "private network.",
            code="insecure_transport",
        )
    return str(url).strip().rstrip("/")


def validate_remote_id(value: str) -> str:
    """Normalize and validate the remote instance UUID."""
    cleaned = str(value or "").strip()
    if not cleaned:
        raise CliError(
            "LUCENT_REMOTE_ID is required (the remote instance UUID shown when "
            "the remote was created).",
            code="bad_remote_id",
        )
    if not _UUID_RE.match(cleaned):
        raise CliError(
            f"{cleaned!r} is not a remote instance UUID (expected the id shown "
            "when the remote was registered, e.g. "
            "2cd3ec5b-f292-40c9-8dd4-4815d13489c7).",
            code="bad_remote_id",
        )
    return cleaned.lower()


def validate_token(value: str) -> str:
    """Validate an agent token's shape without ever echoing it.

    The value is a secret; every error below describes the expected shape and
    never repeats what was supplied.
    """
    cleaned = str(value or "").strip()
    if not cleaned:
        raise CliError(
            "LUCENT_REMOTE_TOKEN is required (the one-time 'lr_...' agent token).",
            code="bad_token",
        )
    if not cleaned.startswith(TOKEN_PREFIX):
        raise CliError(
            "LUCENT_REMOTE_TOKEN must be a remote agent key (prefix 'lr_'). A "
            "normal 'hs_' API key is not valid here.",
            code="bad_token",
        )
    if len(cleaned) <= len(TOKEN_PREFIX):
        raise CliError(
            "LUCENT_REMOTE_TOKEN is only the prefix; the full 'lr_...' value is "
            "required.",
            code="bad_token",
        )
    if any(ch.isspace() for ch in cleaned):
        raise CliError(
            "LUCENT_REMOTE_TOKEN contains whitespace; it is probably wrapped or "
            "truncated by a copy-paste.",
            code="bad_token",
        )
    return cleaned


# ---------------------------------------------------------------------------
# Credential file (write, verify, read)
# ---------------------------------------------------------------------------


def _atomic_write_private(path: Path, text: str) -> None:
    """Write *text* to *path* atomically with mode 0600, never through a symlink."""
    if path.is_symlink():
        raise CliError(
            f"Refusing to write through a symlink: {path}",
            code="unsafe_path",
        )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, ENV_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    # mkstemp's mode is filtered by the umask only for the temp file; chmod the
    # final path so the mode is exact regardless of how the replace behaved.
    os.chmod(path, ENV_MODE)


def verify_private_mode(path: Path) -> int:
    """Stat *path* and raise unless it is exactly 0600 (the post-write check)."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        raise CliError(
            f"Cannot stat {path}: {exc}", code="env_unreadable"
        ) from exc
    if mode != ENV_MODE:
        raise CliError(
            f"Refusing to continue: {path} has mode {mode:04o} but a credential "
            f"file must be 0600. Fix it with `chmod 600 {path}` and re-run.",
            code="insecure_permissions",
        )
    return mode


def _quote_env(value: str) -> str:
    """Quote a value for a POSIX-shell-sourced env file (the wrapper sources it)."""
    if value and _SAFE_ENV_RE.match(value):
        return value
    return shlex.quote(value)


def format_env(values: Mapping[str, str]) -> str:
    """Render the credential file deterministically."""
    lines = [
        "# Lucent remote agent credentials — created by `lucent-cli remote bootstrap`.",
        "# This file holds a credential: keep it at mode 0600 and never commit it.",
        "",
    ]
    ordered = [key for key in ENV_ORDER if _clean(values.get(key))]
    ordered.extend(
        sorted(key for key in values if key not in ENV_ORDER and _clean(values.get(key)))
    )
    for key in ordered:
        lines.append(f"{key}={_quote_env(str(values[key]))}")
    return "\n".join(lines) + "\n"


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a plain ``KEY=value`` env file (quotes stripped, comments ignored)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise CliError(f"Cannot read {path}: {exc}", code="env_unreadable") from exc

    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            quote = value[0]
            inner = value[1:-1]
            if quote == "'":
                value = inner.replace("'\\''", "'")
            else:
                value = inner.replace('\\"', '"').replace("\\\\", "\\")
        values[key] = value
    return values


def write_env_file(
    path: Path, values: Mapping[str, str], *, force: bool = False
) -> str:
    """Create or update the credential file; returns ``created|updated|unchanged``.

    An identical existing file is left alone. A different existing file is never
    overwritten without ``force`` — it may hold the only working copy of a token.
    """
    text = format_env(values)
    if path.exists() or path.is_symlink():
        if path.is_symlink():
            raise CliError(
                f"Refusing to use symlinked credential file {path}",
                code="unsafe_path",
            )
        try:
            existing_text: str | None = path.read_text(encoding="utf-8")
        except OSError:
            existing_text = None
        if existing_text == text:
            os.chmod(path, ENV_MODE)
            verify_private_mode(path)
            return "unchanged"
        if not force:
            raise CliError(
                f"{path} already exists and differs from the configuration being "
                "written. Refusing to overwrite a credential file that may be "
                "working: re-run with --force to replace it, or adopt the "
                "existing remote with --remote-id/--token.",
                code="env_exists",
            )
        _atomic_write_private(path, text)
        verify_private_mode(path)
        return "updated"

    _atomic_write_private(path, text)
    verify_private_mode(path)
    return "created"


# ---------------------------------------------------------------------------
# Resumability state (no secret material)
# ---------------------------------------------------------------------------


def read_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def write_state(path: Path, state: Mapping[str, Any]) -> None:
    payload = dict(state)
    payload["version"] = STATE_VERSION
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_private(
        path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )
    verify_private_mode(path)


# ---------------------------------------------------------------------------
# Host capability discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentScript:
    path: Path | None
    source: str
    searched: tuple[str, ...] = ()


#: The agent script ships inside the installed package at this relative path
#: (see the ``force-include`` block in ``pyproject.toml``).
_SHIPPED_AGENT_RELPATH = Path("_shipped") / "lucent_remote_agent.py"


def _checkout_starting_points(cwd: Path | None) -> list[tuple[str, Path]]:
    """Roots a development checkout may keep ``scripts/lucent_remote_agent.py`` under."""
    starting_points: list[tuple[str, Path]] = []
    spec = importlib.util.find_spec("lucent")
    for location in (spec.submodule_search_locations or []) if spec else []:
        starting_points.append(("Lucent package tree", Path(location).resolve()))
    starting_points.append(("repository checkout", Path(cwd or Path.cwd()).resolve()))
    starting_points.append(("Lucent package tree", Path(__file__).resolve().parent))
    return starting_points


def _installed_agent_locations() -> list[tuple[str, Path]]:
    """Exact paths where an installed wheel keeps the shipped agent script.

    Resolved from the package location rather than through the checkout walk:
    the script is package data, not a ``scripts/`` sibling, so only the exact
    ``_shipped`` path can find it.
    """
    package_dirs: list[Path] = []
    spec = importlib.util.find_spec("lucent")
    for location in (spec.submodule_search_locations or []) if spec else []:
        package_dirs.append(Path(location))
    package_dirs.append(Path(__file__).resolve().parent.parent)
    seen: set[str] = set()
    locations: list[tuple[str, Path]] = []
    for package_dir in package_dirs:
        candidate = package_dir / _SHIPPED_AGENT_RELPATH
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        locations.append(("installed Lucent package", candidate))
    return locations


def locate_agent_script(
    env: Mapping[str, str] | None = None, *, cwd: Path | None = None
) -> AgentScript:
    """Find ``lucent_remote_agent.py`` and say where it came from.

    Search order: ``LUCENT_REMOTE_AGENT``, a checkout / editable package tree,
    the copy the wheel ships under ``lucent/_shipped/``, then ``PATH``. A
    developer tree keeps winning exactly as before; an installed distribution
    is found through its package location. When neither exists the result is
    ``None`` and bootstrap stops rather than write a config that cannot run.
    """
    source = os.environ if env is None else env
    override = _clean(source.get("LUCENT_REMOTE_AGENT"))
    if override:
        candidate = Path(override).expanduser()
        found = candidate if candidate.is_file() else None
        return AgentScript(found, "LUCENT_REMOTE_AGENT", (str(candidate),))

    seen: set[str] = set()
    searched: list[str] = []
    for label, start in _checkout_starting_points(cwd):
        for parent in [start, *start.parents][:8]:
            candidate = parent / "scripts" / "lucent_remote_agent.py"
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            searched.append(key)
            if candidate.is_file():
                return AgentScript(candidate, label, tuple(searched))

    for label, candidate in _installed_agent_locations():
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        searched.append(key)
        if candidate.is_file():
            return AgentScript(candidate.resolve(), label, tuple(searched))

    which = shutil.which("lucent_remote_agent.py")
    if which:
        return AgentScript(Path(which), "PATH", tuple(searched))
    return AgentScript(None, "not found", tuple(searched))


def locate_wrapper(agent: AgentScript) -> Path | None:
    """The shipped start wrapper, only for a checkout layout.

    ``start_remote_agent.sh`` derives its interpreter and agent paths from its
    own repository location, so it cannot start the installed copy; bootstrap
    invokes the shipped agent directly on that layout. Gating on the
    ``scripts/`` directory keeps that distinction explicit instead of finding
    a wrapper whose paths would fail at runtime.
    """
    if agent.path is None or agent.path.parent.name != "scripts":
        return None
    wrapper = agent.path.parent / "start_remote_agent.sh"
    return wrapper if wrapper.is_file() else None



@dataclass(frozen=True)
class InterpreterInfo:
    path: str
    version: tuple[int, int, int] | None
    detail: str

    @property
    def ok(self) -> bool:
        return self.version is not None and self.version >= MIN_PYTHON


#: Console entry point the wheel installs (see ``pyproject.toml``).
REMOTE_AGENT_CONSOLE_SCRIPT = "lucent-remote-agent"
#: Module behind that entry point, used when the script is not on ``PATH``.
REMOTE_AGENT_LAUNCHER_MODULE = "lucent.remote_agent_launcher"


@dataclass(frozen=True)
class AgentLaunch:
    """How bootstrap starts the agent on this layout.

    ``kind`` is one of:

    * ``"wrapper"`` — a checkout, started through ``start_remote_agent.sh``
      exactly as before;
    * ``"console_script"`` — the installed ``lucent-remote-agent`` entry point;
    * ``"launcher_module"`` — ``<venv python> -m lucent.remote_agent_launcher``
      when the console script is not on ``PATH``;
    * ``"unresolved"`` — neither resolves here, so bootstrap prints the direct
      script command and must not claim it started anything.
    """

    kind: str
    argv: tuple[str, ...]
    command_text: str


def _launcher_module_available() -> bool:
    """Whether this CLI's own interpreter can import the shipped launcher."""
    return importlib.util.find_spec(REMOTE_AGENT_LAUNCHER_MODULE) is not None


def resolve_agent_launch(
    *,
    agent: AgentScript,
    wrapper: Path | None,
    interpreter: InterpreterInfo,
    env_path: Path,
    log_path: str,
    poll_seconds: int,
) -> AgentLaunch:
    """Choose the start mechanism once, for both the printed and spawned command.

    A checkout keeps the wrapper first: it owns the interpreter default and the
    one-agent-per-host guard. An installed distribution has no usable wrapper
    (it derives its paths from a repository layout), so it uses the console
    script the wheel installs, falling back to the launcher module in this
    CLI's own environment (``sys.executable``, never a hardcoded path). The
    token is sourced from the credential file in the printed command and passed
    by environment in the spawned one — never on an argument vector.
    """
    if wrapper is not None:
        return AgentLaunch(
            "wrapper",
            (str(wrapper), "--detach"),
            f"{ENV_PATH_ENV}={shlex.quote(str(env_path))} "
            f"{shlex.quote(str(wrapper))} --detach",
        )

    poll_args = ("--poll-seconds", str(poll_seconds))
    console_script = shutil.which(REMOTE_AGENT_CONSOLE_SCRIPT)
    if console_script:
        return AgentLaunch(
            "console_script",
            (console_script, *poll_args),
            f"set -a; . {shlex.quote(str(env_path))}; set +a; "
            f"nohup {shlex.quote(console_script)} --poll-seconds {poll_seconds} "
            f">> {shlex.quote(log_path)} 2>&1 &",
        )

    venv_python = sys.executable
    if venv_python and _launcher_module_available():
        return AgentLaunch(
            "launcher_module",
            (venv_python, "-m", REMOTE_AGENT_LAUNCHER_MODULE, *poll_args),
            f"set -a; . {shlex.quote(str(env_path))}; set +a; "
            f"nohup {shlex.quote(venv_python)} -m {REMOTE_AGENT_LAUNCHER_MODULE} "
            f"--poll-seconds {poll_seconds} >> {shlex.quote(log_path)} 2>&1 &",
        )

    agent_path = str(agent.path) if agent.path is not None else "<agent script>"
    return AgentLaunch(
        "unresolved",
        (),
        f"set -a; . {shlex.quote(str(env_path))}; set +a; "
        f"nohup {shlex.quote(interpreter.path)} {shlex.quote(agent_path)} "
        f"--poll-seconds {poll_seconds} >> {shlex.quote(log_path)} 2>&1 &",
    )


def resolve_agent_interpreter(env: Mapping[str, str] | None = None) -> InterpreterInfo:
    """The interpreter that will run the agent and its Python version.

    ``LUCENT_REMOTE_PYTHON`` when set (the wrapper honours it), otherwise the
    interpreter running this CLI. A configured interpreter is probed with a
    one-line ``-c`` so doctor reports the version that will actually be used.
    """
    source = os.environ if env is None else env
    configured = _clean(source.get("LUCENT_REMOTE_PYTHON"))
    path = configured or sys.executable
    if not path:
        return InterpreterInfo("", None, "no interpreter configured")
    if configured is None or os.path.realpath(path) == os.path.realpath(sys.executable):
        version = tuple(sys.version_info[:3])
        detail = f"python{version[0]}.{version[1]}.{version[2]} (current interpreter)"
        return InterpreterInfo(path, version, detail)
    try:
        completed = subprocess.run(
            [path, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return InterpreterInfo(path, None, f"cannot run {path}: {exc}")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        return InterpreterInfo(path, None, f"cannot run {path}: {detail[:200]}")
    parts = completed.stdout.strip().split(".")
    try:
        version = (int(parts[0]), int(parts[1]), int(parts[2]))
    except (IndexError, ValueError):
        return InterpreterInfo(
            path, None, f"unexpected version output from {path}: {completed.stdout.strip()[:80]}"
        )
    return InterpreterInfo(path, version, f"python{version[0]}.{version[1]}.{version[2]}")


def engine_stack_imports(
    interpreter: InterpreterInfo, *, timeout: float = 120.0
) -> tuple[bool, str]:
    """Whether the ``engine`` executor's stack imports in the agent interpreter."""
    try:
        completed = subprocess.run(
            [interpreter.path, "-c", f"import {ENGINE_IMPORT_TARGET}"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not run {interpreter.path}: {exc}"
    if completed.returncode == 0:
        return True, f"{ENGINE_IMPORT_TARGET} imports"
    lines = (completed.stderr or completed.stdout or "").strip().splitlines()
    tail = lines[-1] if lines else f"exit code {completed.returncode}"
    return False, tail[:300]


def _command_argv(raw: str) -> list[str]:
    """Parse ``LUCENT_REMOTE_COMMAND`` the way the agent does (JSON list or split)."""
    text = raw.strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            return []
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            return [item for item in parsed if item]
        return []
    return shlex.split(text)


def validate_executor(
    executor: str,
    *,
    command: str | None,
    shell: str | None,
    interpreter: InterpreterInfo,
) -> tuple[bool, str]:
    """Check the executor can actually run here, before anything is written."""
    if executor == "noop":
        return True, "noop needs nothing beyond the agent itself"
    if executor == "command":
        if not command:
            return (
                False,
                "the 'command' executor needs --command (a fixed argv, as a JSON "
                "list or a plain string).",
            )
        argv = _command_argv(command)
        if not argv:
            return False, f"--command {command!r} parses to an empty argv."
        if not shutil.which(argv[0]):
            return False, f"command not found on PATH: {argv[0]!r}."
        return True, f"command {argv[0]!r} resolves"
    if executor == "shell":
        candidate = shell or _clean(os.environ.get("SHELL")) or "/bin/sh"
        if not shutil.which(candidate):
            return False, f"shell not found: {candidate!r}."
        return True, f"shell {candidate!r} resolves"
    if executor == "engine":
        if not interpreter.ok:
            return (
                False,
                f"the agent interpreter must be Python >= "
                f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}; {interpreter.detail}.",
            )
        ok, detail = engine_stack_imports(interpreter)
        if not ok:
            return (
                False,
                "the 'engine' executor needs Lucent's Python package (with the "
                "engine SDKs) importable by the agent interpreter; "
                f"{ENGINE_IMPORT_TARGET} failed: {detail}. Install Lucent into "
                "that interpreter, or choose --executor shell, command, or noop.",
            )
        return True, f"{ENGINE_IMPORT_TARGET} imports"
    return False, f"unknown executor {executor!r} (expected {', '.join(EXECUTORS)})"


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BootstrapTarget:
    mode: str  # "register" | "adopt"
    name: str | None
    remote_id: str | None
    token: str | None


def _resolve_target(args: argparse.Namespace) -> BootstrapTarget:
    name = _clean(getattr(args, "name", None))
    remote_id_arg = _clean(getattr(args, "remote_id", None))
    token_arg = _clean(getattr(args, "token", None))
    adopting = bool(remote_id_arg or token_arg)

    if adopting:
        if not (remote_id_arg and token_arg):
            raise CliError(
                "The adoption path needs both --remote-id and --token (the token "
                "is shown once when the remote is created or rotated).",
                exit_code=2,
                code="usage",
            )
        return BootstrapTarget(
            mode="adopt",
            name=name,
            remote_id=validate_remote_id(remote_id_arg),
            token=validate_token(token_arg),
        )
    if not name:
        raise CliError(
            "Provide --name to register a new remote, or --remote-id and "
            "--token to adopt an existing one.",
            exit_code=2,
            code="usage",
        )
    return BootstrapTarget(mode="register", name=name, remote_id=None, token=None)


def _remote_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        items = payload.get("items")
    else:
        items = payload
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _find_remote_by_name(
    api: ApiClient, name: str
) -> dict[str, Any] | None:
    """Exact name match, then case-insensitive, from ``GET /api/remotes``."""
    items = _remote_items(api.get(REMOTES_PATH))
    exact = [item for item in items if str(item.get("name")) == name]
    if exact:
        return exact[0]
    folded = [
        item
        for item in items
        if str(item.get("name", "")).casefold() == name.casefold()
    ]
    return folded[0] if folded else None


def _registration_forbidden(exc: ApiScopeError) -> CliError:
    """Explain a 403 on registration without guessing.

    403 has two unrelated causes: the ``cli`` allowlist has not been widened to
    admit the write (deployment ordering), or the user is not an organization
    owner (role). Name the right one from the server's detail.
    """
    detail = ""
    payload = getattr(exc, "payload", None)
    if isinstance(payload, Mapping):
        raw = payload.get("detail")
        if isinstance(raw, str) and raw.strip():
            detail = raw.strip()
    lowered = detail.lower()
    if "owner" in lowered and "organization" in lowered:
        return CliError(
            "Registering a remote requires the organization owner role "
            f"(POST {REMOTES_PATH}). The signed-in user is not an organization "
            f"owner. Server said: {detail}",
            code="forbidden",
        )
    return CliError(
        f"This server's `cli` key scope does not admit POST {REMOTES_PATH}, so "
        "the remote was NOT registered and nothing was written. This is a "
        "deployment-ordering gap: CLI_ALLOWED_ROUTES in src/lucent/api/deps.py "
        "still lists remotes as read-only. Deploy the allowlist widening, or "
        "adopt an already-registered remote with --remote-id/--token. "
        f"Server said: {detail or exc}",
        code="scope_gap",
    )


def _register_remote(
    api: ApiClient,
    *,
    name: str,
    description: str | None,
    executor: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name}
    if description:
        body["description"] = description
    try:
        payload = api.post(REMOTES_PATH, json=body)
    except ApiScopeError as exc:
        raise _registration_forbidden(exc) from exc
    if not isinstance(payload, Mapping):
        raise CliError(
            "The server returned an unexpected response for remote registration: "
            "expected a JSON object.",
            code="bad_response",
        )
    created = dict(payload)
    remote_id = _clean(created.get("id"))
    if not remote_id:
        raise CliError(
            "The server registered a remote but returned no id; refusing to "
            "write a credential file without one.",
            code="bad_response",
        )
    return created


def _start_agent(
    *,
    launch: AgentLaunch,
    values: Mapping[str, str],
    env_path: Path,
    log_path: str,
) -> int | None:
    """Start the agent detached, passing the token only through the environment.

    Returns the child pid when bootstrap owns it; ``None`` for the wrapper,
    which detaches the agent itself and exits (its pid would be the wrapper's).
    """
    child_env = dict(os.environ)
    child_env.update({key: str(value) for key, value in values.items()})
    child_env[ENV_PATH_ENV] = str(env_path)
    argv = list(launch.argv)

    if launch.kind == "wrapper":
        subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            argv,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return None

    log_handle = open(log_path, "ab", buffering=0)  # noqa: SIM115 - inherited by the child
    try:
        completed = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            argv,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(Path.home()),
        )
    finally:
        log_handle.close()
    return completed.pid


def run_bootstrap(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO | None = None,
    confirm: Callable[[str], bool] | None = None,
) -> int:
    """Provision this machine as a remote. Registered as a ``remote`` action."""
    in_stream = sys.stdin if stdin is None else stdin
    target = _resolve_target(args)
    yes = bool(getattr(args, "yes", False))
    force = bool(getattr(args, "force", False))
    start = bool(getattr(args, "start", False))

    env_path = env_file_path(override=getattr(args, "env_file", None))
    state_path = state_file_path()
    log_path = _clean(getattr(args, "log", None)) or DEFAULT_LOG_PATH
    poll_seconds = int(getattr(args, "poll_seconds", None) or DEFAULT_POLL_SECONDS)
    description = _clean(getattr(args, "description", None))

    if env_path.is_symlink():
        raise CliError(
            f"Refusing to use symlinked credential file {env_path}; point "
            "LUCENT_REMOTE_ENV at a regular file.",
            code="unsafe_path",
        )
    existing = read_env_file(env_path) if env_path.exists() else {}
    existing_token = _clean(existing.get("LUCENT_REMOTE_TOKEN"))
    existing_id = _clean(existing.get("LUCENT_REMOTE_ID"))
    state = read_state(state_path) or {}

    # -- idempotency: a complete, matching configuration is left untouched ----
    if (
        target.mode == "adopt"
        and existing_token == target.token
        and existing_id == target.remote_id
    ):
        verify_private_mode(env_path)
        data = {
            "action": "bootstrap",
            "mode": "adopt",
            "status": "unchanged",
            "remote_id": target.remote_id,
            "remote_name": target.name,
            "env_file": str(env_path),
            "env_file_mode": f"{ENV_MODE:04o}",
            "steps": [],
        }
        if config.json_output:
            _emit(config, data)
        else:
            out.write(
                f"Already configured: {env_path} holds the token for remote "
                f"{target.remote_id} at mode {ENV_MODE:04o}. Nothing to do.\n"
            )
            out.write("Verify it with `lucent-cli remote doctor`.\n")
        return 0

    if (
        target.mode == "register"
        and state.get("name") == target.name
        and _clean(state.get("remote_id")) == existing_id
        and existing_token
    ):
        verify_private_mode(env_path)
        data = {
            "action": "bootstrap",
            "mode": "register",
            "status": "unchanged",
            "remote_id": existing_id,
            "remote_name": target.name,
            "env_file": str(env_path),
            "env_file_mode": f"{ENV_MODE:04o}",
            "steps": list(state.get("steps") or []),
        }
        if config.json_output:
            _emit(config, data)
        else:
            out.write(
                f"Already bootstrapped: remote {target.name!r} (id {existing_id}) "
                f"is configured in {env_path}. Nothing was registered or "
                "overwritten.\n"
            )
            out.write("Verify it with `lucent-cli remote doctor`.\n")
        return 0

    if existing_token and not force:
        # A file exists with a different token (or a different remote). Never
        # replace a working credential silently.
        if target.mode == "adopt" and existing_id != target.remote_id:
            raise CliError(
                f"{env_path} already configures remote {existing_id}, which is not "
                f"{target.remote_id}. Refusing to overwrite it; re-run with "
                "--force if this machine should serve the new remote instead.",
                code="env_exists",
            )
        if target.mode == "adopt" and existing_token != target.token:
            raise CliError(
                f"{env_path} already holds a different agent token for this "
                "remote. Refusing to overwrite a credential that may be working; "
                "re-run with --force after rotating the token.",
                code="env_exists",
            )
        if target.mode == "register":
            raise CliError(
                f"{env_path} already holds a credential for remote "
                f"{existing_id or 'an unknown remote'}. Refusing to overwrite it; "
                "re-run with --force, or adopt that "
                "remote with --remote-id/--token.",
                code="env_exists",
            )

    # -- resolve and validate every local precondition ------------------------
    controller = validate_controller_url(
        config.host, insecure=bool(getattr(args, "insecure", False))
    )
    interpreter = resolve_agent_interpreter()
    executor = _clean(getattr(args, "executor", None)) or "engine"
    if executor not in EXECUTORS:
        raise CliError(
            f"Unknown executor {executor!r} (expected one of: "
            f"{', '.join(EXECUTORS)}).",
            exit_code=2,
            code="usage",
        )
    # The parser stores this as ``executor_command``: a nested ``--command``
    # with the default dest would overwrite the top-level ``command`` attribute
    # and make dispatch think no command was given.
    command = _clean(getattr(args, "executor_command", None))
    shell = _clean(getattr(args, "shell", None))
    home = _clean(getattr(args, "home", None))

    if not interpreter.ok:
        raise CliError(
            f"The agent needs Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}; "
            f"{interpreter.detail}. Set LUCENT_REMOTE_PYTHON to a suitable "
            "interpreter.",
            code="interpreter_unsupported",
        )
    ok, detail = validate_executor(
        executor, command=command, shell=shell, interpreter=interpreter
    )
    if not ok:
        raise CliError(detail, code="executor_unavailable")

    agent = locate_agent_script()
    if agent.path is None:
        searched = "\n  ".join(agent.searched[:8])
        raise CliError(
            "Cannot find lucent_remote_agent.py on this host, so nothing was "
            "written. The installed Lucent package does not include it (an "
            "older wheel?) and no checkout was found. Reinstall Lucent, copy "
            "scripts/lucent_remote_agent.py from a Lucent checkout and set "
            "LUCENT_REMOTE_AGENT to its path, then re-run.\nSearched:\n  "
            + searched,
            code="agent_missing",
        )
    wrapper = locate_wrapper(agent)
    launch = resolve_agent_launch(
        agent=agent,
        wrapper=wrapper,
        interpreter=interpreter,
        env_path=env_path,
        log_path=log_path,
        poll_seconds=poll_seconds,
    )

    if target.mode == "register":
        if not config.api_key:
            raise CliError(
                "Registering a remote needs a signed-in CLI (run "
                "`lucent-cli auth login`). Alternatively adopt a remote that was "
                "registered elsewhere with --remote-id/--token.",
                code="not_authenticated",
            )
        existing_remote = _find_remote_by_name(api, target.name or "")
        if existing_remote is not None:
            found_id = _clean(existing_remote.get("id")) or "<unknown id>"
            raise CliError(
                f"A remote named {target.name!r} already exists (id {found_id}). "
                "Bootstrap will not register it twice. To reuse it, rotate its "
                "token and adopt it:\n"
                f"  lucent-cli remote rotate-token {target.name}\n"
                f"  lucent-cli remote bootstrap --remote-id {found_id} --token lr_... "
                "--yes",
                code="remote_exists",
            )

    # -- plan -----------------------------------------------------------------
    executor_detail = detail
    if not start:
        start_plan = (
            "Print the exact start command; the agent is not started unless "
            "--start is given."
        )
    elif launch.kind == "unresolved":
        start_plan = (
            "Cannot start the agent: no wrapper, console script, or launcher "
            f"module resolves here. The exact command is printed instead; its "
            f"output would go to {log_path}."
        )
    else:
        start_plan = (
            f"Start the agent detached via {launch.kind.replace('_', ' ')}; its "
            f"output goes to {log_path}."
        )
    plan = [
        f"Verify the agent interpreter: {interpreter.path} ({interpreter.detail}); "
        f"must be Python >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}.",
        f"Use the agent script at {agent.path} ({agent.source}).",
        (
            f"Register a new remote named {target.name!r} on {controller} "
            f"(executor: {executor} — {executor_detail})."
            if target.mode == "register"
            else f"Adopt the existing remote {target.remote_id} with the supplied "
            "token; no registration request is made."
        ),
        f"Write the credential file {env_path} with mode {ENV_MODE:04o} (the token "
        "is written there and never echoed).",
        start_plan,
        "Supervision: none. Lucent ships no launchd plist or systemd unit, so the "
        "agent will not restart after a reboot.",
    ]
    warnings: list[str] = []
    if target.mode == "adopt" and _clean(getattr(args, "token", None)):
        warnings.append(
            "The token was supplied on the command line and may be in your shell "
            "history. Prefer the credential file or LUCENT_REMOTE_ENV next time."
        )
    if bool(getattr(args, "insecure", False)):
        warnings.append(
            "Plain http to a non-private controller is allowed only because "
            "--insecure was passed; the token crosses the network in cleartext."
        )
    if force and env_path.exists():
        warnings.append(
            f"--force is replacing the existing credential file at {env_path}."
        )
    if warnings:
        stream = sys.stderr if config.json_output else out
        for warning in warnings:
            stream.write(f"WARNING: {warning}\n")
        stream.flush()

    _confirm_plan(
        "Proceed with bootstrap",
        plan,
        yes=yes,
        config=config,
        out=out,
        stdin=in_stream,
        confirm=confirm,
    )

    # -- execute --------------------------------------------------------------
    steps: list[str] = []
    remote_id = target.remote_id
    token = target.token
    remote_name = target.name
    if target.mode == "adopt":
        remote_name = target.name or target.remote_id
    if target.mode == "register":
        created = _register_remote(
            api,
            name=target.name or "",
            description=description,
            executor=executor,
        )
        remote_id = validate_remote_id(_clean(created.get("id")) or "")
        raw_token = created.get("token")
        token = validate_token(raw_token if isinstance(raw_token, str) else "")
        remote_name = _clean(created.get("name")) or target.name
        steps.append("register")

    assert remote_id is not None and token is not None  # both set by now
    values: dict[str, str] = {
        "LUCENT_CONTROLLER_URL": controller,
        "LUCENT_REMOTE_ID": remote_id,
        "LUCENT_REMOTE_TOKEN": token,
        "LUCENT_REMOTE_EXECUTOR": executor,
        "LUCENT_REMOTE_POLL_SECONDS": str(poll_seconds),
        "LUCENT_REMOTE_LOG": log_path,
    }
    if executor == "command" and command:
        values["LUCENT_REMOTE_COMMAND"] = command
    if executor == "shell":
        values["LUCENT_REMOTE_SHELL"] = (
            shell or _clean(os.environ.get("SHELL")) or "/bin/sh"
        )
    if home:
        values["LUCENT_REMOTE_HOME"] = home

    env_status = write_env_file(env_path, values, force=force)
    steps.append("env_file")
    write_state(
        state_path,
        {
            "name": remote_name,
            "remote_id": remote_id,
            "mode": target.mode,
            "executor": executor,
            "env_file": str(env_path),
            "steps": steps,
        },
    )
    steps.append("state")

    command_text = launch.command_text
    started = start and launch.kind != "unresolved"
    pid: int | None = None
    if started:
        pid = _start_agent(
            launch=launch,
            values=values,
            env_path=env_path,
            log_path=log_path,
        )
        steps.append("start")
    else:
        steps.append("start_skipped" if start else "start_command")
    write_state(
        state_path,
        {
            "name": remote_name,
            "remote_id": remote_id,
            "mode": target.mode,
            "executor": executor,
            "env_file": str(env_path),
            "steps": steps,
        },
    )

    data = {
        "action": "bootstrap",
        "mode": target.mode,
        "status": env_status,
        "remote_id": remote_id,
        "remote_name": remote_name,
        "controller_url": controller,
        "executor": executor,
        "env_file": str(env_path),
        "env_file_mode": f"{ENV_MODE:04o}",
        "agent_script": str(agent.path) if agent.path else None,
        "agent_script_source": agent.source,
        "interpreter": interpreter.path,
        "interpreter_version": interpreter.detail,
        "started": started,
        "start_launcher": launch.kind,
        "pid": pid,
        "start_command": command_text,
        "steps": steps,
        "warnings": warnings,
        "supervision": "none",
    }
    if config.json_output:
        _emit(config, data)
        return 0

    out.write(f"Remote {remote_name!r} is configured on this machine.\n\n")
    out.write(f"  remote id:   {remote_id}\n")
    out.write(f"  controller:  {controller}\n")
    out.write(f"  executor:    {executor}\n")
    out.write(f"  credentials: {env_path} ({ENV_MODE:04o}, {env_status})\n")
    out.write(f"  agent:       {agent.path} ({agent.source})\n")
    out.write(
        "  token:       stored in the credential file; it is not printed here\n"
    )
    if started:
        if pid is not None:
            out.write(f"  started:     pid {pid}; log {log_path}\n")
        else:
            out.write(f"  started:     via {launch.argv[0]}; log {log_path}\n")
        out.write("\n")
    else:
        if start:
            out.write(
                "The agent was NOT started: no wrapper, console script, or "
                "launcher module resolves on this host, so nothing was run.\n\n"
            )
        out.write("Start the agent with:\n")
        out.write(f"  {command_text}\n\n")
    out.write(
        "Supervision: none. Lucent ships no launchd plist or systemd unit, so this "
        "agent will not restart after a reboot or a crash. To supervise it, add "
        "~/Library/LaunchAgents/com.lucent.remote-agent.plist (macOS) or "
        "/etc/systemd/system/lucent-remote-agent.service (Linux).\n\n"
    )
    out.write("Verify the setup with:\n  lucent-cli remote doctor\n")
    return 0


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


@dataclass
class Check:
    """One diagnostic result, with the exact remediation when it failed."""

    name: str
    label: str
    status: str  # "pass" | "fail" | "warn" | "skip"
    detail: str
    fix: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "fix": self.fix,
        }


#: Checks whose failure means the local configuration itself is wrong.
_CONFIG_CHECKS = frozenset(
    {"env_file", "env_values", "interpreter", "agent_script", "executor"}
)
#: A rejected or expired credential is a configuration problem, not liveness.
_CREDENTIAL_CHECKS = frozenset({"token", "token_expiry"})

_VERDICT_FIX = {
    "misconfigured": (
        "Fix the failing checks above; each one names the exact command to run."
    ),
    "unreachable": (
        "The configuration is complete but the controller did not answer. Check "
        "that it is running and reachable from this host (URL, VPN/firewall, "
        "--host); until it is, the agent will log connection errors."
    ),
    "not_polling": (
        "The configuration and token are correct but nothing is polling. Start "
        "the agent (see the fix on the polling check)."
    ),
    "healthy_idle": (
        "The remote is connected and healthy; it has no claimed work right now. "
        "Nothing to do."
    ),
}


def _default_client_factory(config: CliConfig) -> ApiClient:
    """A doctor client with a short timeout: an unreachable host must not hang."""
    return ApiClient(
        config, timeout=DOCTOR_TIMEOUT_SECONDS, retries=0
    )


def _agent_processes() -> list[int] | None:
    """Pids of a running remote agent on this host, or None if undeterminable.

    ``pgrep`` is the same tool the shipped wrapper uses to refuse a second
    poller; the pattern is broadened to every launch form bootstrap can spawn.
    An empty list means "definitely none running"; None means the tool is
    unavailable, which doctor reports as unknown rather than "stopped".
    """
    executable = shutil.which("pgrep")
    if executable is None:
        return None
    try:
        completed = subprocess.run(
            # Match every launch form bootstrap can produce: the agent script
            # (checkout and shipped copy), the `lucent-remote-agent` console
            # script, and `python -m lucent.remote_agent_launcher`. Matching
            # only the script name would report an installed-layout agent as
            # stopped while it is polling. Dots, not a bracket class: macOS
            # pgrep does not match `lucent[._]remote[_-]agent`.
            [executable, "-f", "lucent.remote.agent"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode not in (0, 1):  # 1 is "no match"
        return None
    pids: list[int] = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def _check_env_file(env_path: Path) -> tuple[Check, bool]:
    """Check existence, regular-file shape, and exact 0600. Returns (check, readable)."""
    if not env_path.exists() and not env_path.is_symlink():
        return (
            Check(
                "env_file",
                "credentials file",
                "fail",
                f"{env_path} does not exist",
                "Run `lucent-cli remote bootstrap --name <name>` (or --remote-id "
                "--token) on this machine to create it.",
            ),
            False,
        )
    if env_path.is_symlink():
        return (
            Check(
                "env_file",
                "credentials file",
                "fail",
                f"{env_path} is a symlink; the credential file must be a regular file",
                f"Replace it with a regular file at {env_path} (bootstrap refuses "
                "to write through a symlink).",
            ),
            False,
        )
    if not env_path.is_file():
        return (
            Check(
                "env_file",
                "credentials file",
                "fail",
                f"{env_path} is not a regular file",
                "Point LUCENT_REMOTE_ENV at the credential file.",
            ),
            False,
        )
    try:
        mode = stat.S_IMODE(env_path.stat().st_mode)
    except OSError as exc:
        return (
            Check(
                "env_file",
                "credentials file",
                "fail",
                f"cannot stat {env_path}: {exc}",
                f"Check ownership and permissions on {env_path}.",
            ),
            False,
        )
    if mode != ENV_MODE:
        return (
            Check(
                "env_file",
                "credentials file",
                "fail",
                f"{env_path} is mode {mode:04o}; a credential file must be 0600",
                f"Fix it with `chmod 600 {env_path}` and re-run doctor.",
            ),
            True,
        )
    return (
        Check(
            "env_file",
            "credentials file",
            "pass",
            f"{env_path} is {mode:04o}",
        ),
        True,
    )


def _check_env_values(
    values: Mapping[str, str], *, insecure: bool
) -> tuple[Check, bool, str | None, str | None, str | None]:
    """Validate the three required values plus the executor.

    Returns ``(check, ok, controller_url, remote_id, token)``. Problems are
    reported together so one run shows every missing piece.
    """
    problems: list[str] = []
    controller_url: str | None = None
    remote_id: str | None = None
    token: str | None = None

    raw_url = _clean(values.get("LUCENT_CONTROLLER_URL"))
    if not raw_url:
        problems.append("LUCENT_CONTROLLER_URL is not set")
    else:
        try:
            controller_url = validate_controller_url(raw_url, insecure=insecure)
        except CliError as exc:
            problems.append(str(exc))

    raw_id = _clean(values.get("LUCENT_REMOTE_ID"))
    if not raw_id:
        problems.append("LUCENT_REMOTE_ID is not set")
    else:
        try:
            remote_id = validate_remote_id(raw_id)
        except CliError as exc:
            problems.append(str(exc))

    raw_token = _clean(values.get("LUCENT_REMOTE_TOKEN"))
    if not raw_token:
        problems.append("LUCENT_REMOTE_TOKEN is not set")
    else:
        try:
            token = validate_token(raw_token)
        except CliError as exc:
            problems.append(str(exc))

    executor = _clean(values.get("LUCENT_REMOTE_EXECUTOR")) or "command"
    if executor not in EXECUTORS:
        problems.append(
            f"LUCENT_REMOTE_EXECUTOR is {executor!r}; expected one of "
            f"{', '.join(EXECUTORS)}"
        )

    if problems:
        return (
            Check(
                "env_values",
                "required values",
                "fail",
                "; ".join(problems),
                f"Rewrite {ENV_FILE_NAME} with correct values (bootstrap does this "
                "for you), then re-run doctor.",
            ),
            False,
            controller_url,
            remote_id,
            token,
        )
    return (
        Check(
            "env_values",
            "required values",
            "pass",
            "controller URL, remote id, and 'lr_' token are all set",
        ),
        True,
        controller_url,
        remote_id,
        token,
    )


def _check_interpreter(interpreter: InterpreterInfo) -> Check:
    if interpreter.ok:
        return Check(
            "interpreter",
            "agent interpreter",
            "pass",
            f"{interpreter.path} ({interpreter.detail})",
        )
    return Check(
        "interpreter",
        "agent interpreter",
        "fail",
        f"{interpreter.path} ({interpreter.detail}); Python >= "
        f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]} is required",
        "Install a newer Python or set LUCENT_REMOTE_PYTHON to one, then re-run.",
    )


def _check_agent_script(agent: AgentScript) -> Check:
    if agent.path is not None:
        return Check(
            "agent_script",
            "agent script",
            "pass",
            f"{agent.path} ({agent.source})",
        )
    return Check(
        "agent_script",
        "agent script",
        "fail",
        "scripts/lucent_remote_agent.py was not found",
        "Reinstall Lucent (the wheel bundles the agent) or copy it from a Lucent "
        "checkout and set LUCENT_REMOTE_AGENT to its path.",
    )


def _check_executor(
    executor: str,
    values: Mapping[str, str],
    interpreter: InterpreterInfo,
) -> tuple[list[Check], bool]:
    """Executor prerequisites; the engine check also names the controller flag."""
    checks: list[Check] = []
    if executor == "engine":
        ok, detail = engine_stack_imports(interpreter)
        if ok:
            checks.append(
                Check(
                    "executor",
                    "executor prerequisites",
                    "pass",
                    f"engine: {detail}",
                )
            )
        else:
            checks.append(
                Check(
                    "executor",
                    "executor prerequisites",
                    "fail",
                    f"engine: {detail}",
                    "Install Lucent's package (with the engine SDKs) into "
                    f"{interpreter.path}, or set LUCENT_REMOTE_EXECUTOR to shell, "
                    "command, or noop. The agent refuses to start an 'engine' "
                    "executor it cannot import.",
                )
            )
        checks.append(
            Check(
                "engine_controller",
                "engine sessions",
                "warn",
                "cannot be verified from this host: the controller must have "
                "features.remote_engine_session_enabled (LUCENT_REMOTE_ENGINE_SESSION) "
                "on, or pinned engine tasks fail with an execution-plan error",
                "Enable it in the controller settings if engine-backed work is "
                "expected. Nothing on the remote can read that flag without "
                "claiming a task.",
            )
        )
        return checks, ok

    ok, detail = validate_executor(
        executor,
        command=_clean(values.get("LUCENT_REMOTE_COMMAND")),
        shell=_clean(values.get("LUCENT_REMOTE_SHELL")),
        interpreter=interpreter,
    )
    if ok:
        checks.append(
            Check(
                "executor",
                "executor prerequisites",
                "pass",
                f"{executor}: {detail}",
            )
        )
    else:
        checks.append(
            Check(
                "executor",
                "executor prerequisites",
                "fail",
                f"{executor}: {detail}",
                "Fix the executor entry in the credential file, or re-run "
                "bootstrap with a suitable --executor.",
            )
        )
    return checks, ok


def _check_reachability(
    client_factory: Callable[[CliConfig], Any], controller_url: str
) -> tuple[Check, bool]:
    client = client_factory(CliConfig(host=controller_url))
    try:
        payload = client.get(HEALTH_PATH)
    except ApiConnectionError as exc:
        return (
            Check(
                "controller",
                "controller reachable",
                "fail",
                f"{controller_url} did not answer: {exc}",
                "Check the controller is running and reachable from this host "
                "(URL, VPN/firewall, --host).",
            ),
            False,
        )
    except ApiError as exc:
        return (
            Check(
                "controller",
                "controller reachable",
                "fail",
                f"{controller_url} answered with an error: {exc}",
                "Check the host points at a Lucent instance (GET /api/health "
                "should return JSON).",
            ),
            False,
        )
    finally:
        with contextlib.suppress(Exception):
            client.close()
    status = payload.get("status") if isinstance(payload, Mapping) else None
    detail = f"{controller_url} answered"
    if isinstance(status, str) and status.strip():
        detail += f" (status: {status.strip()})"
    return Check("controller", "controller reachable", "pass", detail), True


def _fetch_remote_metadata(
    client_factory: Callable[[CliConfig], Any],
    *,
    controller_url: str,
    remote_id: str,
    api_key: str,
) -> tuple[dict[str, Any] | None, str]:
    """``GET /api/remotes/{id}`` with the CLI key, for last_seen and expiry."""
    client = client_factory(CliConfig(host=controller_url, api_key=api_key))
    try:
        payload = client.get(f"{REMOTES_PATH}/{remote_id}")
    except ApiAuthError as exc:
        return None, f"the CLI key was rejected ({exc})"
    except ApiScopeError as exc:
        return None, f"the CLI key is not allowed to read remotes ({exc})"
    except ApiConnectionError as exc:
        return None, f"the connection dropped while reading remote metadata ({exc})"
    except ApiError as exc:
        return None, f"the server refused remote metadata ({exc})"
    finally:
        with contextlib.suppress(Exception):
            client.close()
    return (dict(payload) if isinstance(payload, Mapping) else None), ""


def _check_polling(
    *,
    meta: Mapping[str, Any] | None,
    meta_problem: str,
    now: datetime,
    process_scan: Callable[[], list[int] | None],
) -> tuple[Check, bool]:
    """Whether the remote is actually polling — judged before any auth probe."""
    if meta is not None:
        last_seen = _parse_timestamp(meta.get("last_seen_at"))
        if last_seen is None:
            return (
                Check(
                    "polling",
                    "polling",
                    "fail",
                    "the controller has never seen this remote poll (last_seen_at "
                    "is empty)",
                    "Start the agent on this machine and confirm it logs "
                    "'remote agent starting'.",
                ),
                False,
            )
        age = (now - last_seen).total_seconds()
        if age <= RECENT_SECONDS:
            return (
                Check(
                    "polling",
                    "polling",
                    "pass",
                    f"last polled {_human_age(age)} ago",
                ),
                True,
            )
        if age <= STALE_SECONDS:
            return (
                Check(
                    "polling",
                    "polling",
                    "warn",
                    f"last polled {_human_age(age)} ago, longer than the "
                    f"{RECENT_SECONDS}s heartbeat window",
                    "The agent may be starting, throttled, or crash-looping; check "
                    "its log.",
                ),
                True,
            )
        return (
            Check(
                "polling",
                "polling",
                "fail",
                f"last polled {_human_age(age)} ago; nothing is claiming work",
                "Start the agent (or restart it if its log shows it exited).",
            ),
            False,
        )

    pids = process_scan()
    if pids is None:
        return (
            Check(
                "polling",
                "polling",
                "skip",
                "cannot tell: no CLI API key to read last_seen_at, and pgrep is "
                "unavailable to look for a local agent process",
                "Run doctor from a machine with a CLI API key, or check the "
                "agent's log directly.",
            ),
            False,
        )
    if pids:
        listed = ", ".join(str(pid) for pid in pids)
        detail = f"local agent process running (pid {listed})"
        if meta_problem:
            detail += f"; {meta_problem}"
        return Check("polling", "polling", "pass", detail), True
    detail = "no local agent process is running"
    if meta_problem:
        detail += f" and {meta_problem}"
    return (
        Check(
            "polling",
            "polling",
            "fail",
            detail,
            "Start the agent on this machine; if it is already running elsewhere, "
            "run doctor there.",
        ),
        False,
    )


def _check_token_auth(
    client_factory: Callable[[CliConfig], Any],
    *,
    controller_url: str,
    token: str,
) -> tuple[Check, bool]:
    """Prove the agent token authenticates without mutating any state.

    ``GET /api/auth/verify`` authenticates the key, then the remote-agent
    allowlist rejects the route with 403 — which is the expected answer for a
    valid ``lr_`` key and the reason a 403 here is a pass. A heartbeat would
    authenticate too but would refresh ``last_seen_at``, destroying the polling
    evidence this same run just read.
    """
    client = client_factory(CliConfig(host=controller_url, api_key=token))
    try:
        client.get(VERIFY_PATH)
    except ApiAuthError as exc:
        return (
            Check(
                "token",
                "token authenticates",
                "fail",
                f"the server rejected the token: {exc}",
                "The token is invalid, expired, or revoked. Rotate it "
                "(`lucent-cli remote rotate-token <name>`) and re-run bootstrap "
                "with --remote-id/--token.",
            ),
            False,
        )
    except ApiScopeError:
        return (
            Check(
                "token",
                "token authenticates",
                "pass",
                "authenticated (the agent allowlist rejects non-protocol routes, "
                "which is expected for an 'lr_' key)",
            ),
            True,
        )
    except ApiConnectionError as exc:
        return (
            Check(
                "token",
                "token authenticates",
                "fail",
                f"the connection dropped during the probe: {exc}",
                "Retry; if it persists, check the controller and any proxy.",
            ),
            False,
        )
    except ApiError as exc:
        return (
            Check(
                "token",
                "token authenticates",
                "fail",
                f"the probe failed: {exc}",
                "Check the server version; GET /api/auth/verify must exist.",
            ),
            False,
        )
    finally:
        with contextlib.suppress(Exception):
            client.close()
    return (
        Check(
            "token",
            "token authenticates",
            "pass",
            "the server accepted the token",
        ),
        True,
    )


def _check_token_expiry(
    *,
    meta: Mapping[str, Any] | None,
    auth_ok: bool,
    now: datetime,
) -> Check:
    if meta is not None:
        token_info = meta.get("token")
        expires_raw = token_info.get("expires_at") if isinstance(token_info, Mapping) else None
        expires = _parse_timestamp(expires_raw)
        if expires is None:
            return Check(
                "token_expiry",
                "token expiry",
                "pass",
                "no expiry is set on the agent token",
            )
        remaining = (expires - now).total_seconds()
        if remaining <= 0:
            return Check(
                "token_expiry",
                "token expiry",
                "fail",
                f"the token expired {_human_age(-remaining)} ago",
                "Rotate it (`lucent-cli remote rotate-token <name>`), re-run "
                "bootstrap with the new --token, and restart the agent.",
            )
        if remaining <= TOKEN_WARNING_SECONDS:
            return Check(
                "token_expiry",
                "token expiry",
                "warn",
                f"the token expires in {_human_age(remaining)}",
                "Rotate it before it expires; an expired token fails every "
                "request with 401 and the agent exits.",
            )
        return Check(
            "token_expiry",
            "token expiry",
            "pass",
            f"expires in {_human_age(remaining)}",
        )
    if auth_ok:
        return Check(
            "token_expiry",
            "token expiry",
            "pass",
            "not expired (the probe authenticated); the exact expiry needs a CLI "
            "API key",
        )
    return Check(
        "token_expiry",
        "token expiry",
        "skip",
        "cannot be determined without a valid token or a CLI API key",
    )


def _doctor_verdict(
    checks: Sequence[Check], *, health_ok: bool, auth_ok: bool, polling_ok: bool
) -> str:
    if any(
        check.status == "fail"
        for check in checks
        if check.name in _CONFIG_CHECKS or check.name in _CREDENTIAL_CHECKS
    ):
        return "misconfigured"
    if not health_ok:
        return "unreachable"
    if not auth_ok:
        return "misconfigured"
    if not polling_ok:
        return "not_polling"
    return "healthy_idle"


def run_doctor(
    args: argparse.Namespace,
    config: CliConfig,
    *,
    client_factory: Callable[[CliConfig], Any] | None = None,
    out: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    now: datetime | None = None,
    process_scan: Callable[[], list[int] | None] | None = None,
) -> int:
    """Diagnose the remote configuration; registered as a ``remote`` action."""
    source_env = os.environ if env is None else env
    target = sys.stdout if out is None else out
    factory = client_factory or _default_client_factory
    scan = process_scan or _agent_processes
    moment = now or datetime.now(timezone.utc)
    insecure = bool(getattr(args, "insecure", False))

    env_path = env_file_path(
        source_env, override=getattr(args, "env_file", None)
    )
    checks: list[Check] = []

    file_check, readable = _check_env_file(env_path)
    checks.append(file_check)

    values: dict[str, str] = {}
    if readable:
        try:
            values = read_env_file(env_path)
        except CliError as exc:
            values = {}
            checks.append(
                Check(
                    "env_values",
                    "required values",
                    "fail",
                    str(exc),
                    f"Rewrite {env_path} (bootstrap does this for you).",
                )
            )
            readable = False

    values_ok = False
    controller_url: str | None = None
    remote_id: str | None = None
    token: str | None = None
    if readable:
        value_check, values_ok, controller_url, remote_id, token = _check_env_values(
            values, insecure=insecure
        )
        checks.append(value_check)
    elif not any(check.name == "env_values" for check in checks):
        checks.append(
            Check(
                "env_values",
                "required values",
                "skip",
                "the credential file could not be read",
            )
        )

    interpreter = resolve_agent_interpreter(source_env)
    checks.append(_check_interpreter(interpreter))

    agent = locate_agent_script(source_env)
    checks.append(_check_agent_script(agent))

    executor = _clean(values.get("LUCENT_REMOTE_EXECUTOR")) or "command"
    executor_ok = False
    if values_ok and executor in EXECUTORS:
        executor_checks, executor_ok = _check_executor(executor, values, interpreter)
        checks.extend(executor_checks)
    else:
        checks.append(
            Check(
                "executor",
                "executor prerequisites",
                "skip",
                "not checked until the required values are valid",
            )
        )

    health_ok = False
    if controller_url and values_ok:
        reachability, health_ok = _check_reachability(factory, controller_url)
        checks.append(reachability)
    else:
        checks.append(
            Check(
                "controller",
                "controller reachable",
                "skip",
                "no valid controller URL to probe",
            )
        )

    meta: dict[str, Any] | None = None
    meta_problem = ""
    if health_ok and values_ok and remote_id and config.api_key:
        meta, meta_problem = _fetch_remote_metadata(
            factory,
            controller_url=controller_url or config.host,
            remote_id=remote_id,
            api_key=config.api_key,
        )

    if values_ok:
        polling_check, polling_ok = _check_polling(
            meta=meta,
            meta_problem=meta_problem,
            now=moment,
            process_scan=scan,
        )
    else:
        polling_check, polling_ok = (
            Check(
                "polling",
                "polling",
                "skip",
                "no valid configuration to check for polling",
            ),
            False,
        )
    checks.append(polling_check)

    auth_ok = False
    if health_ok and values_ok and token and controller_url:
        token_check, auth_ok = _check_token_auth(
            factory, controller_url=controller_url, token=token
        )
        checks.append(token_check)
    else:
        checks.append(
            Check(
                "token",
                "token authenticates",
                "skip",
                "not checked until the controller is reachable and the token parses",
            )
        )

    checks.append(
        _check_token_expiry(meta=meta, auth_ok=auth_ok, now=moment)
    )

    verdict = _doctor_verdict(
        checks, health_ok=health_ok, auth_ok=auth_ok, polling_ok=polling_ok
    )
    verdict_fix = _VERDICT_FIX[verdict]
    data = {
        "action": "doctor",
        "verdict": verdict,
        "verdict_detail": verdict_fix,
        "controller_url": controller_url,
        "remote_id": remote_id,
        "env_file": str(env_path),
        "env_file_mode": (
            f"{stat.S_IMODE(env_path.stat().st_mode):04o}"
            if env_path.is_file()
            else None
        ),
        "checks": [check.as_dict() for check in checks],
    }
    if config.json_output:
        _emit(config, data)
    else:
        target.write("Lucent remote doctor\n")
        target.write(f"  controller: {controller_url or '(not configured)'}\n")
        target.write(f"  remote id:  {remote_id or '(not configured)'}\n")
        target.write(f"  env file:   {env_path}\n\n")
        width = max(len(check.label) for check in checks)
        for check in checks:
            target.write(
                f"  {check.status.upper():<4}  {check.label:<{width}}  {check.detail}\n"
            )
            if check.fix:
                target.write(f"        fix: {check.fix}\n")
        target.write(f"\nVerdict: {verdict.upper().replace('_', ' ')}\n")
        target.write(f"  {verdict_fix}\n")
    return 0 if verdict == "healthy_idle" else 1
