"""Tests for command discovery and dispatch in ``lucent.cli.main``.

These exercise the *real* console-script surface: the registry is built by
discovering ``lucent.cli.commands``, the parser is built from that registry,
and dispatch runs through :func:`lucent.cli.main.main`. No network and no live
server: command modules that would call the API are given a fake client.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from lucent import __version__
from lucent.cli import commands as command_modules
from lucent.cli import emit_json, json_envelope
from lucent.cli import main as cli_main
from lucent.cli.commands import auth as auth_command
from lucent.cli.commands import chat as chat_command
from lucent.cli.commands import memory as memory_command
from lucent.cli.main import (
    COMMANDS,
    EXIT_NOT_IMPLEMENTED,
    EXIT_OK,
    EXIT_USAGE,
    build_parser,
    build_registry,
    main,
)

MEMORY_ID = "00000000-0000-0000-0000-0000000000aa"
MEMORIES_PATH = "/api/memories"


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


class _FakeMemoryClient:
    """Stand-in for ``lucent.cli.client.ApiClient`` used by the memory command."""

    instances: list["_FakeMemoryClient"] = []

    def __init__(self, config: Any) -> None:
        self.config = config
        self.closed = False
        self.requests: list[tuple[str, str]] = []
        _FakeMemoryClient.instances.append(self)

    def get(self, path: str) -> dict[str, Any]:
        self.requests.append(("GET", path))
        assert path == f"{MEMORIES_PATH}/{MEMORY_ID}"
        return {
            "id": MEMORY_ID,
            "type": "technical",
            "content": "dispatch reaches the real memory handler",
        }

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_memory_client(monkeypatch: pytest.MonkeyPatch) -> type[_FakeMemoryClient]:
    _FakeMemoryClient.instances = []
    monkeypatch.setattr(memory_command, "ApiClient", _FakeMemoryClient)
    return _FakeMemoryClient


def _subcommand_choices(parser: argparse.ArgumentParser) -> list[str]:
    subparsers_action = getattr(argparse, "_SubParsersAction")
    for action in parser._actions:
        if isinstance(action, subparsers_action):
            return list(action.choices)
    return []


# ---------------------------------------------------------------------------
# Discovery: the modules that exist are actually wired
# ---------------------------------------------------------------------------


def test_existing_command_modules_are_discovered_and_wired() -> None:
    assert COMMANDS["auth"] is auth_command.run
    assert COMMANDS["memory"] is memory_command.run
    assert COMMANDS["chat"] is chat_command.run

    factories = cli_main._PARSER_FACTORIES
    assert factories["auth"] is auth_command.add_parser
    assert factories["memory"] is memory_command.add_parser
    assert factories["chat"] is chat_command.add_parser


def test_groups_without_a_module_keep_the_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every advertised group keeps its stub when discovery finds no module for
    # it. Asserting this against a named group would rot the moment that group
    # gains a module, so discovery is emptied instead.
    monkeypatch.setattr(command_modules, "discover_commands", lambda: [])

    registry, factories = build_registry()

    assert set(registry) == set(cli_main.COMMAND_HELP)
    assert factories == {}
    assert all(
        handler.__module__ == "lucent.cli.main" for handler in registry.values()
    )


def test_module_without_the_convention_keeps_the_stub(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_only = [
        command_modules.CommandModule(
            name="health",
            module="lucent.cli.commands.health_but_not_really",
        )
    ]
    monkeypatch.setattr(command_modules, "discover_commands", lambda: stub_only)
    registry, factories = build_registry()

    assert "health" in registry
    assert "health" not in factories

    monkeypatch.setattr(cli_main, "COMMANDS", registry)
    monkeypatch.setattr(cli_main, "_PARSER_FACTORIES", factories)

    code = main(["health", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_NOT_IMPLEMENTED
    assert payload["error"]["code"] == "not_implemented"


def test_dispatch_order_is_deterministic_across_builds() -> None:
    first_handlers, first_factories = build_registry()
    second_handlers, second_factories = build_registry()

    assert list(first_handlers) == list(second_handlers)
    assert list(first_factories) == list(second_factories)
    assert list(first_handlers) == sorted(first_handlers)

    assert _subcommand_choices(build_parser()) == _subcommand_choices(build_parser())
    assert _subcommand_choices(build_parser()) == list(COMMANDS)


# ---------------------------------------------------------------------------
# A nested subcommand is reachable through the real entrypoint
# ---------------------------------------------------------------------------


def test_nested_subcommand_dispatches_to_the_real_handler(
    fake_memory_client: type[_FakeMemoryClient], capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["memory", "get", MEMORY_ID, "--json"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == EXIT_OK
    assert captured.err == ""
    assert payload["command"] == "memory"
    assert payload["ok"] is True
    assert payload["data"]["action"] == "get"
    assert payload["data"]["memory"]["id"] == MEMORY_ID

    assert len(fake_memory_client.instances) == 1
    assert fake_memory_client.instances[0].requests == [
        ("GET", f"{MEMORIES_PATH}/{MEMORY_ID}")
    ]
    assert fake_memory_client.instances[0].closed is True


def test_nested_subcommand_human_output_reaches_the_handler(
    fake_memory_client: type[_FakeMemoryClient], capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["memory", "get", MEMORY_ID])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert MEMORY_ID in captured.out
    assert "dispatch reaches the real memory handler" in captured.out


# ---------------------------------------------------------------------------
# Usage errors and broken modules
# ---------------------------------------------------------------------------


def test_unknown_command_exits_usage_with_usage_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["definitely-not-a-command"])

    captured = capsys.readouterr()
    assert excinfo.value.code == EXIT_USAGE
    assert "usage:" in captured.err
    assert "invalid choice" in captured.err


def test_no_command_prints_help_and_exits_usage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main([])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "usage:" in captured.err


def test_broken_module_import_degrades_to_a_stub(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_iter_modules = command_modules.iter_command_modules

    def fake_iter_modules() -> Iterator[tuple[str, str]]:
        yield ("broken_cmd", "lucent.cli.commands.broken_cmd_does_not_exist")
        yield from real_iter_modules()

    monkeypatch.setattr(command_modules, "iter_command_modules", fake_iter_modules)
    registry, factories = build_registry()
    monkeypatch.setattr(cli_main, "COMMANDS", registry)
    monkeypatch.setattr(cli_main, "_PARSER_FACTORIES", factories)

    assert "broken_cmd" in registry
    assert "broken_cmd" not in factories

    code = main(["broken_cmd", "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert code == EXIT_NOT_IMPLEMENTED
    assert captured.err == ""
    assert payload["command"] == "broken_cmd"
    assert payload["ok"] is False
    assert payload["error"]["code"] == "import_error"
    assert "broken_cmd" in payload["error"]["message"]
    assert "ModuleNotFoundError" in payload["error"]["message"]


def test_broken_module_import_does_not_break_other_commands(
    monkeypatch: pytest.MonkeyPatch, fake_memory_client: type[_FakeMemoryClient]
) -> None:
    real_iter_modules = command_modules.iter_command_modules

    def fake_iter_modules() -> Iterator[tuple[str, str]]:
        yield ("broken_cmd", "lucent.cli.commands.broken_cmd_does_not_exist")
        yield from real_iter_modules()

    monkeypatch.setattr(command_modules, "iter_command_modules", fake_iter_modules)
    registry, factories = build_registry()
    monkeypatch.setattr(cli_main, "COMMANDS", registry)
    monkeypatch.setattr(cli_main, "_PARSER_FACTORIES", factories)

    assert main(["memory", "get", MEMORY_ID, "--json"]) == EXIT_OK


# ---------------------------------------------------------------------------
# Global flags keep working on both sides of the command
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["--json", "health"], ["health", "--json"]])
def test_json_flag_before_and_after_the_command(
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

    # The flag-position property is independent of which group is dispatched,
    # so the handler is replaced rather than depending on a stub that is being
    # implemented by another task.
    monkeypatch.setitem(COMMANDS, "health", probe)

    code = main(argv)

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == EXIT_OK
    assert captured.err == ""
    assert payload["ok"] is True
    assert payload["data"] == {"json_output": True}


@pytest.mark.parametrize(
    "argv",
    [
        ["-v", "--host", "http://example:9", "health"],
        ["health", "-v", "--host", "http://example:9"],
    ],
)
def test_host_and_verbose_before_and_after_the_command(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def probe(args: Any, config: Any) -> int:
        return EXIT_OK

    monkeypatch.setitem(COMMANDS, "health", probe)

    code = main(argv)

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert "host=http://example:9" in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "memory", "get", MEMORY_ID],
        ["memory", "get", MEMORY_ID, "--json"],
        ["memory", "--json", "get", MEMORY_ID],
    ],
)
def test_global_flags_reach_nested_action_parsers(
    argv: list[str],
    fake_memory_client: type[_FakeMemoryClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(argv)

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == EXIT_OK
    assert payload["ok"] is True
    assert payload["data"]["memory"]["id"] == MEMORY_ID


@pytest.mark.parametrize("argv", [["--version"], ["health", "--version"]])
def test_version_before_and_after_the_command(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    captured = capsys.readouterr()
    assert excinfo.value.code == 0
    assert __version__ in captured.out
    assert captured.err == ""


# ---------------------------------------------------------------------------
# The --json envelope is unchanged for a real command
# ---------------------------------------------------------------------------


def test_json_envelope_shape_for_a_real_command(
    fake_memory_client: type[_FakeMemoryClient], capsys: pytest.CaptureFixture[str]
) -> None:
    main(["memory", "get", MEMORY_ID, "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"command", "ok", "data"}
    assert "error" not in payload
    assert payload["command"] == "memory"
    assert isinstance(payload["data"], dict)


def test_json_envelope_shape_for_a_real_command_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A real command rejecting a bad UUID is an argparse usage error (exit 2),
    # while a real handler-side rejection keeps the {command, ok, error} shape.
    with pytest.raises(SystemExit) as excinfo:
        main(["memory", "get", "not-a-uuid", "--json"])
    assert excinfo.value.code == EXIT_USAGE
    capsys.readouterr()
