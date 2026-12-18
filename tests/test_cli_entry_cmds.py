"""Tests for the ``lucent-cli`` entrypoint commands added after dispatch.

Covers the interactive-first bare invocation (REPL launch, non-TTY guard,
``--help``/``--version``), the ``config`` group, and the ``health`` probe. No
test contacts a live server: the HTTP layer is mocked everywhere and the REPL is
replaced with a probe handler.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest

from lucent import __version__
from lucent.cli import main as cli_main
from lucent.cli.commands import config as config_command
from lucent.cli.commands import health as health_command
from lucent.cli.config import DEFAULT_HOST, CliConfig
from lucent.cli.main import COMMANDS, EXIT_OK, EXIT_USAGE, main

SECRET = "hs_supersecret_do_not_print"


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


def _config_file(tmp_path: Path) -> Path:
    return tmp_path / "xdg" / "lucent" / "config.toml"


def _write_config(tmp_path: Path, text: str, *, mode: int = 0o600) -> Path:
    path = _config_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _read_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


class _FakeTty:
    """Minimal stdin stand-in whose ``isatty`` reports a terminal."""

    def __init__(self, tty: bool = True) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


# ---------------------------------------------------------------------------
# Bare invocation: interactive-first
# ---------------------------------------------------------------------------


def test_bare_invocation_launches_the_repl(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def probe(args: Any, config: Any) -> int:
        seen["message"] = args.message
        seen["host"] = config.host
        return EXIT_OK

    monkeypatch.setattr(sys, "stdin", _FakeTty(True))
    monkeypatch.setenv("LUCENT_CLI_API_KEY", SECRET)
    monkeypatch.setattr(cli_main, "COMMANDS", {**COMMANDS, "chat": probe})

    code = main([])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert seen["message"] == []
    assert seen["host"] == DEFAULT_HOST
    assert "usage:" not in captured.err


def test_bare_invocation_without_a_key_names_auth_login(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def probe(args: Any, config: Any) -> int:  # pragma: no cover - must not run
        raise AssertionError("the REPL must not start without a key")

    monkeypatch.setattr(sys, "stdin", _FakeTty(True))
    monkeypatch.setattr(cli_main, "COMMANDS", {**COMMANDS, "chat": probe})

    code = main([])

    captured = capsys.readouterr()
    assert code != 0
    assert "auth login" in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""


def test_bare_invocation_on_non_tty_prints_help_and_exits_usage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def probe(args: Any, config: Any) -> int:  # pragma: no cover - must not run
        raise AssertionError("a piped invocation must not start the REPL")

    monkeypatch.setattr(sys, "stdin", _FakeTty(False))
    monkeypatch.setenv("LUCENT_CLI_API_KEY", SECRET)
    monkeypatch.setattr(cli_main, "COMMANDS", {**COMMANDS, "chat": probe})

    code = main([])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "usage:" in captured.err
    assert "\x1b" not in captured.out
    assert "\x1b" not in captured.err


@pytest.mark.parametrize("argv", [["--help"], ["--version"]])
def test_help_and_version_still_exit_zero(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", _FakeTty(True))

    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    captured = capsys.readouterr()
    assert excinfo.value.code == EXIT_OK
    assert captured.err == ""
    if argv == ["--version"]:
        assert __version__ in captured.out
    else:
        assert "usage:" in captured.out


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_config_path_prints_the_resolved_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["config", "path"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert str(_config_file(tmp_path)) in captured.out
    assert "\x1b" not in captured.out


def test_config_show_reports_sources_and_never_emits_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_config(
        tmp_path,
        'host = "http://configured:1234"\n'
        f'api_key = "{SECRET}"\n'
        'default_agent = "lucent-dev"\n',
    )

    code = main(["config", "show"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert SECRET not in captured.out
    assert SECRET not in captured.err
    assert "configured" in captured.out
    assert "http://configured:1234" in captured.out
    assert "config file" in captured.out


def test_config_show_json_reports_key_only_as_a_boolean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_config(tmp_path, f'api_key = "{SECRET}"\n')

    code = main(["config", "show", "--json"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert SECRET not in captured.out
    payload = json.loads(captured.out)
    assert payload["command"] == "config"
    assert payload["ok"] is True
    data = payload["data"]
    assert data["api_key_configured"] is True
    assert data["settings"]["api_key"] == {
        "configured": True,
        "source": "config file",
    }
    assert "value" not in data["settings"]["api_key"]


def test_config_get_single_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_config(tmp_path, 'host = "http://configured:1234"\n')

    code = main(["config", "get", "host"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert captured.out.strip() == "http://configured:1234"


def test_config_get_api_key_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_config(tmp_path, f'api_key = "{SECRET}"\n')

    code = main(["config", "get", "api_key"])

    captured = capsys.readouterr()
    assert code != 0
    assert SECRET not in captured.out
    assert SECRET not in captured.err
    assert "auth login" in captured.err


def test_config_set_api_key_refuses_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["config", "set", "api_key", SECRET])

    captured = capsys.readouterr()
    assert code != 0
    assert SECRET not in captured.out
    assert SECRET not in captured.err
    assert "auth login" in captured.err
    assert not _config_file(tmp_path).exists()


def test_config_set_host_rejects_a_malformed_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["config", "set", "host", "not-a-url"])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "http://" in captured.err
    assert not _config_file(tmp_path).exists()


def test_config_set_output_rejects_an_unsupported_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["config", "set", "output", "yaml"])

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "human" in captured.err and "json" in captured.err
    assert not _config_file(tmp_path).exists()


def test_config_set_writes_the_selected_profile_and_preserves_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_config(
        tmp_path,
        'default_profile = "work"\n'
        'custom_key = "keep-me"\n'
        "\n"
        "[profiles.work]\n"
        'host = "http://work:1111"\n'
        f'api_key = "{SECRET}"\n'
        "\n"
        "[profiles.personal]\n"
        'host = "http://personal:2222"\n'
        'default_agent = "agent-x"\n',
    )
    monkeypatch.setenv("LUCENT_CLI_PROFILE", "work")

    code = main(["config", "set", "host", "http://work:3333"])

    assert code == EXIT_OK
    data = _read_toml(path)
    assert data["custom_key"] == "keep-me"
    assert data["profiles"]["work"]["host"] == "http://work:3333"
    assert data["profiles"]["work"]["api_key"] == SECRET
    assert data["profiles"]["personal"] == {
        "host": "http://personal:2222",
        "default_agent": "agent-x",
    }


def test_config_set_creates_a_new_file_at_0600(tmp_path: Path) -> None:
    code = main(["config", "set", "host", "http://127.0.0.1:9999"])

    path = _config_file(tmp_path)
    assert code == EXIT_OK
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _read_toml(path)["host"] == "http://127.0.0.1:9999"


def test_config_set_preserves_0600_on_an_existing_file(tmp_path: Path) -> None:
    path = _write_config(tmp_path, 'host = "http://old:1"\n', mode=0o600)

    code = main(["config", "set", "host", "http://new:2"])

    assert code == EXIT_OK
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_config_profiles_lists_and_marks_the_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_config(
        tmp_path,
        'default_profile = "work"\n'
        "\n"
        "[profiles.work]\n"
        'host = "http://work:1"\n'
        "\n"
        "[profiles.personal]\n"
        'host = "http://personal:2"\n',
    )

    code = main(["config", "profiles"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert "Default profile: work" in captured.out
    assert "* work" in captured.out
    assert "personal" in captured.out


def test_config_use_profile_switches_the_default(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        'default_profile = "work"\n'
        "\n"
        "[profiles.work]\n"
        'host = "http://work:1"\n'
        "\n"
        "[profiles.personal]\n"
        'host = "http://personal:2"\n',
    )

    code = main(["config", "use-profile", "personal"])

    assert code == EXIT_OK
    data = _read_toml(path)
    assert data["default_profile"] == "personal"
    assert data["profiles"]["work"]["host"] == "http://work:1"
    assert data["profiles"]["personal"]["host"] == "http://personal:2"


def test_config_use_profile_rejects_an_unknown_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_config(tmp_path, '[profiles.work]\nhost = "http://work:1"\n')

    code = main(["config", "use-profile", "nope"])

    captured = capsys.readouterr()
    assert code != 0
    assert "not found" in captured.err
    assert "available: work" in captured.err


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------


def _healthy_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/health"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"status": "healthy"})

    return httpx.MockTransport(handler)


def test_health_healthy_reports_status_body_and_latency(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = CliConfig(host="http://127.0.0.1:8766")

    code = health_command.run(
        argparse.Namespace(), config, transport=_healthy_transport()
    )

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert "is healthy" in captured.out
    assert "HTTP 200" in captured.out
    assert "ms" in captured.out
    assert '"status": "healthy"' in captured.out
    assert "\x1b" not in captured.out


def test_health_unhealthy_reports_non_200(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"status": "degraded"})

    config = CliConfig(host="http://127.0.0.1:8766")
    code = health_command.run(
        argparse.Namespace(), config, transport=httpx.MockTransport(handler)
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "reachable but unhealthy" in captured.out
    assert "HTTP 503" in captured.out
    assert "check the server logs" in captured.out.lower()


def _raising_transport(exc: Exception) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.MockTransport(handler)


def test_health_unreachable_refused_is_named(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = CliConfig(host=DEFAULT_HOST)
    transport = _raising_transport(httpx.ConnectError("[Errno 61] Connection refused"))

    code = health_command.run(argparse.Namespace(), config, transport=transport)

    captured = capsys.readouterr()
    assert code == 1
    assert "unreachable" in captured.out
    assert "refused" in captured.out
    assert "running locally" in captured.out
    assert "config show" in captured.out


def test_health_unreachable_dns_is_named(capsys: pytest.CaptureFixture[str]) -> None:
    config = CliConfig(host="http://no-such-host.invalid")
    transport = _raising_transport(
        httpx.ConnectError("Name or service not known")
    )

    code = health_command.run(argparse.Namespace(), config, transport=transport)

    captured = capsys.readouterr()
    assert code == 1
    assert "DNS" in captured.out
    assert "config show" in captured.out


def test_health_unreachable_timeout_is_named(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = CliConfig(host="http://127.0.0.1:9")
    transport = _raising_transport(httpx.ConnectTimeout("timed out"))

    code = health_command.run(argparse.Namespace(), config, transport=transport)

    captured = capsys.readouterr()
    assert code == 1
    assert "timed out" in captured.out
    assert "running locally" in captured.out


def test_health_json_envelope_needs_no_api_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = health_command.HealthResult(
        host=DEFAULT_HOST,
        kind="healthy",
        latency_ms=1.5,
        status_code=200,
        body={"status": "healthy"},
    )
    monkeypatch.setattr(health_command, "_probe", lambda *a, **k: result)

    assert not os.environ.get("LUCENT_CLI_API_KEY")
    code = main(["health", "--json"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == EXIT_OK
    assert set(payload) == {"command", "ok", "data"}
    assert payload["command"] == "health"
    assert payload["ok"] is True
    assert payload["data"]["healthy"] is True
    assert payload["data"]["reachable"] is True
    assert payload["data"]["status"] == 200
    assert payload["data"]["body"] == {"status": "healthy"}
    assert isinstance(payload["data"]["latency_ms"], float)


def test_health_sends_no_authorization_header(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LUCENT_CLI_API_KEY", SECRET)
    config = CliConfig(host=DEFAULT_HOST, api_key=SECRET)

    code = health_command.run(
        argparse.Namespace(), config, transport=_healthy_transport()
    )

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert SECRET not in captured.out
    assert SECRET not in captured.err


# ---------------------------------------------------------------------------
# Command-module convention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module", [config_command, health_command])
def test_new_command_module_follows_the_convention(module: Any) -> None:
    assert callable(module.add_parser)
    assert callable(module.run)
    assert module.COMMANDS[module.COMMAND_NAME] is module.run
