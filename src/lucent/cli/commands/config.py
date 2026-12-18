"""``lucent-cli config`` — inspect and edit the CLI configuration.

A thin front end over :mod:`lucent.cli.config`: precedence (flag >
``LUCENT_CLI_*`` environment > profile > built-in default), profile selection,
and the 0600 file mode all live there. This module only reads values, reports
which source won, and writes updates.

The API key is a credential. It is never printed — in human or JSON output,
under any command — and ``config set api_key`` is refused outright because a
command line lands in shell history and process listings. Users are directed to
``lucent-cli auth login`` instead.

Writes re-serialize the parsed TOML, so every unrelated key and every other
profile is preserved. Comments in the file are not preserved by a rewrite; that
is the documented cost of editing through this command.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lucent.cli import emit_json, json_envelope
from lucent.cli.config import (
    ENV_PREFIX,
    OUTPUT_CHOICES,
    PROFILE_FIELDS,
    CliConfig,
    _read_config_file,
    _selected_profile_values,
    config_path,
    ensure_config_file,
)
from lucent.cli.errors import CliError

COMMAND_NAME = "config"

#: Order in which ``show`` prints the settings.
DISPLAY_FIELDS = (
    "host",
    "api_key",
    "default_agent",
    "default_model",
    "default_remote",
    "output",
)

#: Fields that a bare TOML key may use without quoting.
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")

_LOGIN_HINT = "Run `lucent-cli auth login` to store a key securely."


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _emit(config: CliConfig, *, data: Any) -> None:
    if config.json_output:
        emit_json(json_envelope(command=COMMAND_NAME, ok=True, data=data))


def _path_of(config: CliConfig) -> Path:
    return config.config_path if config.config_path is not None else config_path()


def _profile_label(config: CliConfig) -> str:
    return config.profile if config.profile is not None else "flat (no profile)"


def _read(path: Path) -> dict[str, Any]:
    return _read_config_file(path)


def _file_values(config: CliConfig) -> dict[str, str]:
    """The selected profile's values as they appear in the file."""
    path = _path_of(config)
    data = _read(path)
    if not data:
        return {}
    _, values = _selected_profile_values(data, path, requested=config.profile)
    return values


def _source_for(
    field: str,
    *,
    config: CliConfig,
    args: argparse.Namespace,
    file_values: dict[str, str],
) -> str:
    """Name the layer that supplied *field*'s effective value."""
    if field == "host" and getattr(args, "host", None):
        return "--host"
    if field == "output" and getattr(args, "json", False):
        return "--json"
    env_name = f"{ENV_PREFIX}{field.upper()}"
    if os.environ.get(env_name):
        return f"environment ({env_name})"
    if field in file_values:
        return "config file"
    if field in {"host", "output"}:
        return "built-in default"
    return "unset"


def _profile_source(config: CliConfig, args: argparse.Namespace) -> str:
    if getattr(args, "profile", None):
        return "--profile"
    env_name = f"{ENV_PREFIX}PROFILE"
    if os.environ.get(env_name):
        return f"environment ({env_name})"
    if config.profile is not None:
        return "config file"
    return "none (flat configuration)"


# ---------------------------------------------------------------------------
# TOML writing
# ---------------------------------------------------------------------------


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return repr(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        # JSON string escaping is a compatible subset of TOML basic strings.
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise CliError(
        f"Cannot preserve a {type(value).__name__} value in the config file."
    )


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.match(key) else json.dumps(key, ensure_ascii=False)


def _dump_table(lines: list[str], prefix: str, table: dict[str, Any]) -> None:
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


def _dump_toml(data: dict[str, Any]) -> str:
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


def _write(path: Path, data: dict[str, Any]) -> None:
    """Write *data* to *path*, preserving the 0600 mode (creating if absent)."""
    target = ensure_config_file(path)
    target.write_text(_dump_toml(data), encoding="utf-8")
    os.chmod(target, 0o600)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _path_action(config: CliConfig) -> int:
    path = _path_of(config)
    _emit(config, data={"path": str(path), "found": config.config_found})
    if not config.json_output:
        print(str(path))
    return 0


def _show(args: argparse.Namespace, config: CliConfig) -> int:
    path = _path_of(config)
    file_values = _file_values(config)

    settings: dict[str, dict[str, Any]] = {}
    for field in DISPLAY_FIELDS:
        source = _source_for(
            field, config=config, args=args, file_values=file_values
        )
        if field == "api_key":
            settings[field] = {
                "configured": bool(config.api_key),
                "source": source,
            }
        else:
            settings[field] = {
                "value": getattr(config, field, None),
                "source": source,
            }

    data = {
        "path": str(path),
        "found": config.config_found,
        "profile": config.profile,
        "profile_source": _profile_source(config, args),
        "api_key_configured": bool(config.api_key),
        "settings": settings,
    }

    if config.json_output:
        _emit(config, data=data)
        return 0

    print(f"Config file: {path} ({'found' if config.config_found else 'not found'})")
    print(f"Profile:     {_profile_label(config)} "
          f"[{_profile_source(config, args)}]")
    print("")
    for field in DISPLAY_FIELDS:
        setting = settings[field]
        if field == "api_key":
            value = "configured" if setting["configured"] else "not configured"
        else:
            value = setting["value"] if setting["value"] is not None else "-"
        print(f"{field:<14} = {value}   [{setting['source']}]")
    return 0


def _get(args: argparse.Namespace, config: CliConfig) -> int:
    key = getattr(args, "key", None)
    if key == "api_key":
        raise CliError(
            "Refusing to print the API key. " + _LOGIN_HINT,
            code="refused",
        )
    if key not in PROFILE_FIELDS:
        raise CliError(
            f"Unknown config key {key!r} "
            f"(expected one of: {', '.join(PROFILE_FIELDS)})",
            exit_code=2,
            code="usage",
        )

    file_values = _file_values(config)
    source = _source_for(key, config=config, args=args, file_values=file_values)
    value = getattr(config, key, None)

    _emit(config, data={"key": key, "value": value, "source": source})
    if not config.json_output:
        if value:
            print(value)
        else:
            print(f"lucent-cli: {key} is not set ({source})", file=sys.stderr)
            return 1
    return 0


def _validated(key: str, value: str) -> str:
    cleaned = value.strip()
    if key == "host":
        parts = urlsplit(cleaned)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise CliError(
                f"Invalid host {value!r}: expected an http:// or https:// URL.",
                exit_code=2,
                code="usage",
            )
        return cleaned
    if key == "output":
        lowered = cleaned.lower()
        if lowered not in OUTPUT_CHOICES:
            raise CliError(
                f"Invalid output mode {value!r} "
                f"(expected one of: {', '.join(OUTPUT_CHOICES)}).",
                exit_code=2,
                code="usage",
            )
        return lowered
    return cleaned


def _set(args: argparse.Namespace, config: CliConfig) -> int:
    key = getattr(args, "key", None)
    raw_value = getattr(args, "value", "")

    if key == "api_key":
        raise CliError(
            "Refusing to write api_key through `config set`: the value would "
            "land in shell history and process listings. " + _LOGIN_HINT,
            code="refused",
        )
    if key not in PROFILE_FIELDS:
        raise CliError(
            f"Unknown config key {key!r} "
            f"(expected one of: {', '.join(PROFILE_FIELDS)})",
            exit_code=2,
            code="usage",
        )

    value = _validated(key, str(raw_value))
    path = _path_of(config)
    data = _read(path)

    if config.profile is None:
        data[key] = value
    else:
        profiles = data.setdefault("profiles", {})
        if not isinstance(profiles, dict):
            raise CliError(
                f"Invalid config file {path}: 'profiles' must be a table."
            )
        table = profiles.setdefault(config.profile, {})
        if not isinstance(table, dict):
            raise CliError(
                f"Invalid config file {path}: "
                f"profiles.{config.profile} must be a table."
            )
        table[key] = value

    _write(path, data)

    data_out = {
        "action": "set",
        "key": key,
        "value": value,
        "profile": config.profile,
        "path": str(path),
    }
    _emit(config, data=data_out)
    if not config.json_output:
        where = (
            f"profile {config.profile!r}"
            if config.profile is not None
            else "the flat configuration"
        )
        print(f"Set {key} in {where} ({path}).")
    return 0


def _profiles(config: CliConfig) -> int:
    path = _path_of(config)
    data = _read(path)
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        raise CliError(f"Invalid config file {path}: 'profiles' must be a table.")

    names = sorted(profiles)
    default = data.get("default_profile")
    if default is None and "default" in profiles:
        default = "default"

    entries = [{"name": name, "default": name == default} for name in names]
    _emit(
        config,
        data={
            "path": str(path),
            "default_profile": default,
            "profiles": entries,
            "flat": not names,
        },
    )
    if not config.json_output:
        if not names:
            print(
                f"No named profiles in {path}; values are stored as flat "
                "top-level keys."
            )
            return 0
        print(f"Default profile: {default or '(none set)'}")
        for entry in entries:
            marker = "*" if entry["default"] else " "
            print(f" {marker} {entry['name']}")
    return 0


def _use_profile(args: argparse.Namespace, config: CliConfig) -> int:
    name = getattr(args, "name", None)
    path = _path_of(config)
    data = _read(path)
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        raise CliError(f"Invalid config file {path}: 'profiles' must be a table.")

    if name not in profiles:
        available = ", ".join(sorted(profiles)) or "none"
        raise CliError(
            f"Profile {name!r} not found in {path} (available: {available})."
        )

    data["default_profile"] = name
    _write(path, data)

    _emit(
        config,
        data={"action": "use-profile", "profile": name, "path": str(path)},
    )
    if not config.json_output:
        print(f"Default profile is now {name!r} ({path}).")
    return 0


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``config`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Show and edit CLI configuration",
        description="Show and edit CLI configuration.",
    )
    actions = parser.add_subparsers(
        dest="config_command", metavar="ACTION", required=True
    )

    actions.add_parser(
        "path",
        help="Print the resolved config file path",
        description="Print the resolved config file path.",
    )
    actions.add_parser(
        "show",
        help="Show effective settings and which source won",
        description=(
            "Show effective settings and which source won for each value. The "
            "API key is reported only as configured/not configured."
        ),
    )
    get = actions.add_parser(
        "get",
        help="Print one effective value",
        description="Print one effective value. The API key is never printed.",
    )
    get.add_argument("key", metavar="KEY", help="Config key to read")

    set_ = actions.add_parser(
        "set",
        help="Write one value to the selected profile",
        description=(
            "Write one value to the selected profile (or the flat config when "
            "no profile is selected). The API key cannot be set this way."
        ),
    )
    set_.add_argument("key", metavar="KEY", help="Config key to write")
    set_.add_argument("value", metavar="VALUE", help="Value to write")

    actions.add_parser(
        "profiles",
        help="List profiles and mark the default",
        description="List profiles and mark the default.",
    )
    use = actions.add_parser(
        "use-profile",
        help="Switch the default profile",
        description="Switch the default profile.",
    )
    use.add_argument("name", metavar="NAME", help="Profile to make default")
    return parser


def run(args: argparse.Namespace, config: CliConfig) -> int:
    """Dispatch a ``config`` action. Registered as ``COMMANDS['config']``."""
    action = getattr(args, "config_command", None)
    if action == "path":
        return _path_action(config)
    if action == "show":
        return _show(args, config)
    if action == "get":
        return _get(args, config)
    if action == "set":
        return _set(args, config)
    if action == "profiles":
        return _profiles(config)
    if action == "use-profile":
        return _use_profile(args, config)
    raise CliError(
        "Choose a config action: path, show, get, set, profiles, or use-profile.",
        exit_code=2,
        code="usage",
    )


COMMANDS = {COMMAND_NAME: run}

__all__ = [
    "COMMANDS",
    "DISPLAY_FIELDS",
    "add_parser",
    "run",
]
