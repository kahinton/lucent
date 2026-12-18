"""Tests for ``lucent.cli.main``.

Covers global flags, the stable ``--json`` envelope, dispatch through the
command registry, and that every registered command group is reachable.
"""

from __future__ import annotations

import importlib
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from lucent import __version__
from lucent.cli import commands as command_modules
from lucent.cli import emit_json, json_envelope
from lucent.cli import main as cli_main
from lucent.cli.commands import auth as auth_command
from lucent.cli.errors import ConfigError
from lucent.cli.main import (
    COMMANDS,
    EXIT_NOT_IMPLEMENTED,
    EXIT_OK,
    EXIT_USAGE,
    main,
)


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for var in (
        "LUCENT_CLI_HOST",
        "LUCENT_CLI_PROFILE",
        "LUCENT_CLI_OUTPUT",
        "LUCENT_CLI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Global flags
# ---------------------------------------------------------------------------


def test_version_prints_version_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out
    assert captured.err == ""


def test_help_lists_every_registered_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])

    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    for command in COMMANDS:
        assert command in captured.out


def test_no_command_prints_help_and_returns_usage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main([])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "usage:" in captured.err


def test_unknown_command_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["definitely-not-a-command"])

    assert excinfo.value.code == EXIT_USAGE
    assert "invalid choice" in capsys.readouterr().err


def test_verbose_reports_resolution_without_the_api_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LUCENT_CLI_API_KEY", "hs_supersecret")

    def probe(args: Any, config: Any) -> int:
        return EXIT_OK

    # A probe handler keeps this about flag resolution and never touches a
    # live command (health, chat, ...) whose behavior is its own concern.
    monkeypatch.setitem(COMMANDS, "health", probe)

    code = main(["-v", "--host", "http://example:9", "health"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert "host=http://example:9" in captured.err
    assert "hs_supersecret" not in captured.out
    assert "hs_supersecret" not in captured.err


# ---------------------------------------------------------------------------
# Command registry and dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_every_registered_command_group_is_reachable(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every advertised group is reachable, whether implemented or a stub.

    A real group is a nested subparser: a bare ``lucent-cli <group>`` is an
    argparse usage error by design, so reachability is proven by its ``--help``
    rendering and by the registry pointing at the module's own ``run``. A group
    without a parser factory is the exit-3 stub and is reached by dispatching
    it. Which groups are which is discovered, never hard-coded, so this test
    keeps its meaning as siblings implement more groups.
    """
    assert callable(COMMANDS[command])

    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])
    assert help_exit.value.code == EXIT_OK
    assert command in capsys.readouterr().out

    if command in cli_main._PARSER_FACTORIES:
        item = next(
            item for item in command_modules.discover_commands() if item.name == command
        )
        assert item.conforms
        assert COMMANDS[command] is item.run

        with pytest.raises(SystemExit) as group_help:
            main([command, "--help"])
        assert group_help.value.code == EXIT_OK
        assert "usage:" in capsys.readouterr().out
        return

    code = main([command])

    captured = capsys.readouterr()
    assert code == EXIT_NOT_IMPLEMENTED
    assert command in captured.err
    assert "not implemented" in captured.err.lower()


@pytest.mark.parametrize(
    "command", sorted(item.name for item in command_modules.discover_commands())
)
def test_every_discovered_group_renders_help(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Discovery drives the tree: every advertised group must render ``--help``.

    This is driven by :func:`discover_commands`, not by the registry, so a
    module that is discovered but cannot build its parser (a missing import, a
    raising factory) fails here instead of showing up as an unusable group.
    """
    with pytest.raises(SystemExit) as excinfo:
        main([command, "--help"])

    captured = capsys.readouterr()
    assert excinfo.value.code == EXIT_OK
    assert captured.out.startswith("usage: lucent-cli")
    assert command in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("argv", [["--json", "health"], ["health", "--json"]])
def test_json_flag_works_before_or_after_the_command(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def probe(args: Any, config: Any) -> int:
        emit_json(
            json_envelope(
                command="health",
                ok=True,
                data={"json_output": config.json_output},
            )
        )
        return EXIT_OK

    monkeypatch.setitem(COMMANDS, "health", probe)

    code = main(argv)

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == EXIT_OK
    assert captured.err == ""
    assert payload == {
        "command": "health",
        "ok": True,
        "data": {"json_output": True},
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "definitely-not-a-command"],
        ["--json", "config"],
        ["--json", "health", "--nope"],
    ],
)
def test_json_usage_errors_emit_a_json_envelope(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A parse error under ``--json`` must not be the one silent path.

    Handler and config errors already emit the shared envelope; an unknown
    command, a missing action, or a bad flag is still a usage outcome a
    machine consumer has to be able to parse.
    """
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert excinfo.value.code == EXIT_USAGE
    assert captured.err == ""
    assert set(payload) == {"command", "ok", "error"}
    assert payload["ok"] is False
    assert set(payload["error"]) == {"code", "message"}
    assert payload["error"]["code"] == "usage"


def test_bare_json_invocation_emits_a_json_usage_envelope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_main, "_stdin_is_tty", lambda: False)

    code = main(["--json"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == EXIT_USAGE
    assert set(payload) == {"command", "ok", "error"}
    assert payload["error"]["code"] == "usage"


def test_representative_json_output_is_parseable_and_shape_stable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One unauthenticated command, two runs, the same top-level shape."""
    shapes = []
    for _ in range(2):
        code = main(["--json", "config", "show"])
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert code == EXIT_OK
        assert captured.err == ""
        shapes.append((set(payload), set(payload["data"])))

    assert shapes[0] == shapes[1]
    assert shapes[0][0] == {"command", "ok", "data"}


class _FakeAuthClient:
    """Stand-in for ``lucent.cli.client.ApiClient``; no socket is opened."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.closed = False

    def get(self, path: str) -> dict[str, Any]:
        assert path == "/api/health"
        return {"status": "healthy"}

    def close(self) -> None:
        self.closed = True


def test_json_envelope_is_stable_and_has_no_extra_keys(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A real command with a mocked transport: the envelope contract is
    # load-bearing and must not be asserted through a group that is scheduled
    # to stop being a stub.
    monkeypatch.setattr(auth_command, "ApiClient", _FakeAuthClient)

    main(["auth", "status", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"command", "ok", "data"}
    assert ("data" in payload) + ("error" in payload) == 1
    assert payload["command"] == "auth"
    assert payload["ok"] is True
    assert isinstance(payload["data"], dict)


def test_dispatch_receives_resolved_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def probe(args: Any, config: Any) -> int:
        seen["host"] = config.host
        seen["profile"] = config.profile
        seen["json"] = config.json_output
        return EXIT_OK

    monkeypatch.setitem(COMMANDS, "probe", probe)
    monkeypatch.setenv("LUCENT_CLI_HOST", "http://env:1111")

    code = main(["probe", "--host", "http://flag:2222"])

    assert code == EXIT_OK
    assert seen == {"host": "http://flag:2222", "profile": None, "json": False}


def test_handler_exit_code_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(args: Any, config: Any) -> int:
        return 7

    monkeypatch.setitem(COMMANDS, "probe", fail)

    assert main(["probe"]) == 7


def test_config_error_emits_a_json_error_envelope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "lucent").mkdir()
    (tmp_path / "lucent" / "config.toml").write_text("host = [oops\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    code = main(["health", "--json"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 1
    assert captured.err == ""
    assert payload["ok"] is False
    assert payload["command"] == "health"
    assert payload["error"]["code"] == "config_error"


def test_handler_cli_error_is_reported_with_its_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def explode(args: Any, config: Any) -> int:
        raise ConfigError("boom")

    monkeypatch.setitem(COMMANDS, "probe", explode)

    code = main(["probe", "--json"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 1
    assert payload["error"] == {"code": "config_error", "message": "boom"}


# ---------------------------------------------------------------------------
# Packaging: the console scripts and the data the wheel must carry
# ---------------------------------------------------------------------------


def test_console_scripts_resolve_and_the_shipped_agent_is_declared() -> None:
    """`lucent-cli` must be its own entry point, and `_shipped` must ship.

    The remote agent lives outside every packaged directory, so only the
    ``force-include`` block can carry it into the wheel; a fresh
    ``pip install`` would otherwise have no agent to bootstrap with. The two
    scripts must also stay distinct: ``lucent`` is the server, not the client.
    """
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    scripts = pyproject["project"]["scripts"]
    assert scripts["lucent"] == "lucent.server:main"
    assert scripts["lucent-cli"] == "lucent.cli.main:main"
    assert scripts["lucent"] != scripts["lucent-cli"]

    for target in (scripts["lucent"], scripts["lucent-cli"]):
        module_name, _, attribute = target.partition(":")
        resolved = getattr(importlib.import_module(module_name), attribute)
        assert callable(resolved)

    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    destinations = set(force_include.values())
    assert "lucent/_shipped/lucent_remote_agent.py" in destinations
    assert "lucent/_shipped/start_remote_agent.sh" in destinations
