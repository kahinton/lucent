"""Configuration resolution for ``lucent-cli``.

Source order, highest precedence first:

1. command-line flags (``--host``, ``--profile``, ``--json``)
2. ``LUCENT_CLI_*`` environment variables
3. the selected profile in ``$XDG_CONFIG_HOME/lucent/config.toml``
   (``~/.config/lucent/config.toml`` when ``XDG_CONFIG_HOME`` is unset)
4. built-in defaults (host ``http://127.0.0.1:8766``, output ``human``)

The config file supports both a flat layout and named profiles::

    default_profile = "work"

    [profiles.default]
    host = "http://127.0.0.1:8766"
    default_agent = "lucent-dev"

    [profiles.work]
    host = "https://lucent.example.com"
    api_key = "hs_..."

A profile name reaches this module from ``--profile``, ``LUCENT_CLI_PROFILE``,
or the file's ``default_profile`` key, in that order. When no profile is
selected and the file has no ``[profiles.default]``, top-level keys are used.

The ``api_key`` is a credential: it never appears in ``repr()`` or
:meth:`CliConfig.public_dict`, and nothing here writes it to output. Writers
must create the file through :func:`ensure_config_file`, which enforces 0600.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lucent.cli.errors import ConfigError

#: Where the CLI looks for the server when nothing is configured.
DEFAULT_HOST = "http://127.0.0.1:8766"
DEFAULT_OUTPUT = "human"
OUTPUT_CHOICES = ("human", "json")

CONFIG_DIR_NAME = "lucent"
CONFIG_FILE_NAME = "config.toml"
ENV_PREFIX = "LUCENT_CLI_"

#: Fields a profile (or the flat top level) may set.
PROFILE_FIELDS = (
    "host",
    "api_key",
    "default_agent",
    "default_model",
    "default_reasoning_effort",
    "default_approval_mode",
    "default_remote",
    "local_root",
    "output",
)

#: The turn defaults a slash command may persist. Kept separate from the whole
#: of :data:`PROFILE_FIELDS` so a caller can never write ``api_key`` through the
#: settings path.
TURN_DEFAULT_FIELDS = ("default_reasoning_effort", "default_approval_mode")

CONFIG_TEMPLATE = """\
# Lucent CLI configuration.
# Profiles are selected with --profile, LUCENT_CLI_PROFILE, or default_profile.
#
# default_profile = "default"
#
# [profiles.default]
# host = "http://127.0.0.1:8766"
# api_key = "hs_..."
# default_agent = "lucent-dev"
# default_model = "claude-sonnet-4-5"
# default_reasoning_effort = "high"
# default_approval_mode = "ask"
# default_remote = "kyles-macbook"
# local_root = "/Users/you/projects"
# output = "human"
"""


@dataclass(frozen=True)
class CliConfig:
    """The fully resolved configuration a command handler receives."""

    host: str = DEFAULT_HOST
    #: Never render this. ``repr=False`` keeps it out of tracebacks and logs;
    #: public_dict() reports only whether a key is configured.
    api_key: str | None = field(default=None, repr=False)
    default_agent: str | None = None
    default_model: str | None = None
    #: Reasoning effort and tool approval persist as profile defaults; an
    #: explicit flag or a slash-command choice for the session overrides them.
    default_reasoning_effort: str | None = None
    default_approval_mode: str | None = None
    default_remote: str | None = None
    #: The one directory client-executed tools may read on this machine. It is
    #: a grant, not a credential, but ``None`` means the bridge is unavailable:
    #: the CLI never falls back to the current working directory.
    local_root: str | None = None
    output: str = DEFAULT_OUTPUT
    profile: str | None = None
    verbose: bool = False
    config_path: Path | None = None
    config_found: bool = False

    @property
    def json_output(self) -> bool:
        """True when machine-readable output is selected for this invocation."""
        return self.output == "json"

    def public_dict(self) -> dict[str, Any]:
        """Config safe to print: the API key is exposed only as a boolean."""
        return {
            "host": self.host,
            "profile": self.profile,
            "default_agent": self.default_agent,
            "default_model": self.default_model,
            "default_reasoning_effort": self.default_reasoning_effort,
            "default_approval_mode": self.default_approval_mode,
            "default_remote": self.default_remote,
            "local_root": self.local_root,
            "output": self.output,
            "config_path": str(self.config_path) if self.config_path is not None else None,
            "config_found": self.config_found,
            "api_key_configured": bool(self.api_key),
        }


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------


def _clean(value: object) -> str | None:
    """Return a stripped non-empty string, or None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _home(env: Mapping[str, str]) -> Path:
    home = _clean(env.get("HOME"))
    return Path(home).expanduser() if home else Path.home()


def config_home(env: Mapping[str, str] | None = None) -> Path:
    """Directory holding the CLI config, honouring ``XDG_CONFIG_HOME``."""
    source = os.environ if env is None else env
    xdg = _clean(source.get("XDG_CONFIG_HOME"))
    if xdg:
        return Path(xdg).expanduser() / CONFIG_DIR_NAME
    return _home(source) / ".config" / CONFIG_DIR_NAME


def config_path(env: Mapping[str, str] | None = None) -> Path:
    """Full path to ``config.toml``."""
    return config_home(env) / CONFIG_FILE_NAME


# ---------------------------------------------------------------------------
# File reading
# ---------------------------------------------------------------------------


def _read_config_file(path: Path) -> dict[str, Any]:
    """Parse *path*, returning an empty mapping when the file does not exist."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from exc

    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Invalid TOML in config file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"Invalid config file {path}: expected a TOML table")
    return data


def _profile_values(
    table: Mapping[str, Any], path: Path, *, where: str
) -> dict[str, str]:
    """Pull the known string fields out of one table, validating their types."""
    values: dict[str, str] = {}
    for key in PROFILE_FIELDS:
        if key not in table:
            continue
        value = table[key]
        if not isinstance(value, str):
            raise ConfigError(
                f"Invalid config file {path}: {where}{key} must be a string"
            )
        cleaned = value.strip()
        if cleaned:
            values[key] = cleaned
    return values


def _selected_profile_values(
    data: Mapping[str, Any],
    path: Path,
    *,
    requested: str | None,
) -> tuple[str | None, dict[str, str]]:
    """Resolve the active profile table, returning its name and field values.

    ``requested`` is the flag/environment profile name. When it is absent, a
    ``[profiles.default]`` table wins; otherwise the flat top level is used.
    """
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ConfigError(f"Invalid config file {path}: 'profiles' must be a table")

    file_default = _clean(data.get("default_profile"))
    if "default_profile" in data and not isinstance(data["default_profile"], str):
        raise ConfigError(
            f"Invalid config file {path}: default_profile must be a string"
        )

    selected = requested or file_default
    if selected is None and "default" in profiles:
        selected = "default"

    if selected is None:
        values = _profile_values(data, path, where="")
        return None, values

    if selected not in profiles:
        available = ", ".join(sorted(profiles)) or "none"
        raise ConfigError(
            f"Profile {selected!r} not found in {path} (available: {available})"
        )
    table = profiles[selected]
    if not isinstance(table, dict):
        raise ConfigError(f"Invalid config file {path}: profiles.{selected} must be a table")

    # Flat top-level keys act as the base for every profile; the selected
    # profile overrides them field by field.
    values = _profile_values(data, path, where="")
    values.update(_profile_values(table, path, where=f"profiles.{selected}."))
    return selected, values


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _normalise_host(value: str, *, source: str) -> str:
    host = value.rstrip("/")
    if not host.startswith(("http://", "https://")) or host in {"http:", "https:"}:
        raise ConfigError(
            f"Invalid host from {source}: {value!r} (expected an http:// or https:// URL)"
        )
    return host


def resolve_config(
    *,
    host: str | None = None,
    profile: str | None = None,
    json_output: bool = False,
    verbose: bool = False,
    env: Mapping[str, str] | None = None,
    config_file: Path | None = None,
) -> CliConfig:
    """Resolve configuration from flags, environment, profile, and defaults."""
    source = os.environ if env is None else env
    path = Path(config_file) if config_file is not None else config_path(source)
    data = _read_config_file(path)
    config_found = path.is_file()

    requested_profile = _clean(profile) or _clean(source.get(f"{ENV_PREFIX}PROFILE"))
    selected_profile, file_values = _selected_profile_values(
        data, path, requested=requested_profile
    )

    def pick(field_name: str) -> str | None:
        env_value = _clean(source.get(f"{ENV_PREFIX}{field_name.upper()}"))
        if env_value is not None:
            return env_value
        return _clean(file_values.get(field_name))

    flag_host = _clean(host)
    env_host = _clean(source.get(f"{ENV_PREFIX}HOST"))
    file_host = _clean(file_values.get("host"))
    if flag_host is not None:
        resolved_host, host_source = flag_host, "--host"
    elif env_host is not None:
        resolved_host, host_source = env_host, f"{ENV_PREFIX}HOST"
    elif file_host is not None:
        resolved_host, host_source = file_host, f"config file {path}"
    else:
        resolved_host, host_source = DEFAULT_HOST, "built-in default"

    resolved_output = (
        "json"
        if json_output
        else (pick("output") or DEFAULT_OUTPUT).lower()
    )
    if resolved_output not in OUTPUT_CHOICES:
        raise ConfigError(
            f"Invalid output mode {resolved_output!r} "
            f"(expected one of: {', '.join(OUTPUT_CHOICES)})"
        )

    return CliConfig(
        host=_normalise_host(resolved_host, source=host_source),
        api_key=pick("api_key"),
        default_agent=pick("default_agent"),
        default_model=pick("default_model"),
        default_reasoning_effort=pick("default_reasoning_effort"),
        default_approval_mode=pick("default_approval_mode"),
        default_remote=pick("default_remote"),
        # A grant, so it is read from the environment/file like the other
        # profile fields; an explicit --local-root flag overrides it at the
        # command layer. save_profile_default cannot write it.
        local_root=pick("local_root"),
        output=resolved_output,
        profile=selected_profile,
        verbose=verbose,
        config_path=path,
        config_found=config_found,
    )


# ---------------------------------------------------------------------------
# File creation
# ---------------------------------------------------------------------------


def ensure_config_file(
    path: Path | None = None, *, env: Mapping[str, str] | None = None
) -> Path:
    """Create the config file if absent and enforce 0600 on it.

    Existing content is never rewritten; an existing file only has its
    permissions tightened to owner-read/write. Symlinks are refused so the
    chmod cannot be redirected at another file.
    """
    target = Path(path) if path is not None else config_path(env)
    if target.is_symlink():
        raise ConfigError(f"Refusing to use symlinked config file {target}")

    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if target.is_symlink() or not target.is_file():
            raise ConfigError(f"Config path is not a regular file: {target}") from None
        os.chmod(target, 0o600)
        return target

    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(CONFIG_TEMPLATE)
    # The mode passed to os.open is filtered by the umask; chmod makes 0600 exact.
    os.chmod(target, 0o600)
    return target


# ---------------------------------------------------------------------------
# Persisting a turn default
# ---------------------------------------------------------------------------

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_value(value: Any) -> str:
    """Render one scalar/list as TOML.

    JSON string escaping is a compatible subset of TOML basic strings, which is
    why a string is delegated to :func:`json.dumps`. Tables are handled by
    :func:`_dump_toml`; anything else is refused rather than silently written
    in a form that would not parse back.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise ConfigError(
        f"Cannot preserve a {type(value).__name__} value in the config file."
    )


def _toml_key(key: Any) -> str:
    text = str(key)
    return text if _BARE_KEY.match(text) else json.dumps(text, ensure_ascii=False)


def _dump_table(lines: list[str], prefix: str, table: Mapping[str, Any]) -> None:
    scalars = [(key, value) for key, value in table.items() if not isinstance(value, dict)]
    if scalars:
        lines.append(f"[{prefix}]")
        for key, value in scalars:
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, value in table.items():
        if isinstance(value, dict):
            if lines:
                lines.append("")
            _dump_table(lines, f"{prefix}.{_toml_key(key)}", value)


def _dump_toml(data: Mapping[str, Any]) -> str:
    lines: list[str] = []
    for key, value in data.items():
        if not isinstance(value, dict):
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, value in data.items():
        if isinstance(value, dict):
            if lines:
                lines.append("")
            _dump_table(lines, _toml_key(key), value)
    if not lines:
        return ""
    return "\n".join(lines).rstrip() + "\n"


def save_profile_default(
    key: str,
    value: str,
    *,
    profile: str | None = None,
    path: Path | None = None,
) -> Path:
    """Persist one turn default in the selected profile, keeping everything else.

    Only :data:`TURN_DEFAULT_FIELDS` may be written through this path, so the
    stored credential and connection settings cannot be reached from a slash
    command. The existing file is read back and re-serialised rather than
    replaced with a template, the write is atomic, and the file stays 0600.
    """
    if key not in TURN_DEFAULT_FIELDS:
        raise ConfigError(f"Refusing to persist unknown setting {key!r}")
    target = Path(path) if path is not None else config_path()
    data = _read_config_file(target)
    # Creates the file (0600) if absent and refuses a symlink before any write.
    ensure_config_file(target)

    if profile is None:
        data[key] = value
    else:
        profiles = data.setdefault("profiles", {})
        if not isinstance(profiles, dict):
            raise ConfigError(f"Invalid config file {target}: 'profiles' must be a table")
        table = profiles.setdefault(profile, {})
        if not isinstance(table, dict):
            raise ConfigError(
                f"Invalid config file {target}: profiles.{profile} must be a table"
            )
        table[key] = value

    temporary = target.with_name(target.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(_dump_toml(data))
        os.replace(temporary, target)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    os.chmod(target, 0o600)
    return target
