"""Tests for login flow *selection* (host classification + flag overrides).

The rule under test: a local (loopback) host defaults to PKCE loopback, any
other host defaults to the device flow, and ``--loopback``/``--device``
override the classification. The security-relevant assertions are:

* an unresolvable host is classified REMOTE (fail toward the flow that works
  anywhere), never LOCAL;
* a loopback failure names the different-machines remedy and does **not**
  silently switch to the device flow;
* the device flow prints the verification URL and code before any
  browser-related attempt, because over SSH the printed values are the whole
  contract.

Everything runs against mocked transports, stub resolvers, or a stubbed
listener; no DNS lookup, browser, or Lucent server is involved.
"""

from __future__ import annotations

import argparse
import socket
from pathlib import Path

import httpx
import pytest

from lucent.cli import auth as auth_module
from lucent.cli.auth import (
    AuthError,
    AuthFlow,
    Credential,
    HostKind,
    LoopbackBindError,
    choose_flow,
    classify_host,
    login_with_device,
)
from lucent.cli.client import ApiClient
from lucent.cli.commands import auth as auth_command
from lucent.cli.config import CliConfig, resolve_config

SECRET_KEY = "hs_flow_choice_secret_never_printed_1234567890"

LOCAL_HOST = "http://127.0.0.1:8766"
REMOTE_HOST = "http://192.168.1.10:8766"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for var in (
        "LUCENT_CLI_HOST",
        "LUCENT_CLI_API_KEY",
        "LUCENT_CLI_PROFILE",
        "LUCENT_CLI_OUTPUT",
    ):
        monkeypatch.delenv(var, raising=False)


def _config(tmp_path: Path, host: str) -> CliConfig:
    return resolve_config(
        env={},
        config_file=tmp_path / "lucent" / "config.toml",
        host=host,
    )


def _addrinfo(*addresses: str) -> list[tuple]:
    """Build ``getaddrinfo``-shaped results for *addresses*."""
    infos: list[tuple] = []
    for address in addresses:
        if ":" in address:
            infos.append(
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))
            )
        else:
            infos.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)))
    return infos


def _device_start(verification_uri: str = "http://127.0.0.1:8766/api/auth/cli/device") -> dict:
    return {
        "device_code": "device-code-1",
        "user_code": "ABCD-EFGH",
        "verification_uri": verification_uri,
        "expires_in": 600,
        "interval": 5,
    }


def _token_payload() -> dict:
    return {
        "access_token": SECRET_KEY,
        "token_type": "Bearer",
        "expires_in": 7_776_000,
        "scopes": ["cli"],
        "key_name": "cli:tester",
    }


def _client(config: CliConfig, handler) -> ApiClient:
    return ApiClient(
        config,
        transport=httpx.MockTransport(handler),
        sleep=lambda _seconds: None,
    )


# ============================================================================
# Host classification
# ============================================================================


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "http://127.0.0.1:8766",
        "http://127.1.2.3:8766",
        "::1",
        "[::1]",
        "http://[::1]:8766",
        "localhost",
        "http://localhost:8766",
        "LOCALHOST.",
    ],
)
def test_loopback_hosts_classify_local(host: str) -> None:
    assert classify_host(host) is HostKind.LOCAL


@pytest.mark.parametrize(
    "host",
    ["192.168.1.10", "http://192.168.1.10:8766", "http://10.0.0.5:8766"],
)
def test_lan_ip_classifies_remote(host: str) -> None:
    assert classify_host(host) is HostKind.REMOTE


def test_dns_name_classifies_remote() -> None:
    resolver = lambda *_args, **_kwargs: _addrinfo("203.0.113.10")  # noqa: E731
    assert (
        classify_host("https://lucent.example.com", resolver=resolver)
        is HostKind.REMOTE
    )


def test_dns_name_resolving_to_loopback_classifies_local() -> None:
    resolver = lambda *_args, **_kwargs: _addrinfo("127.0.0.1")  # noqa: E731
    assert classify_host("http://auth.internal:8766", resolver=resolver) is HostKind.LOCAL


def test_name_with_mixed_resolution_classifies_remote() -> None:
    resolver = lambda *_args, **_kwargs: _addrinfo("127.0.0.1", "203.0.113.10")  # noqa: E731
    assert classify_host("http://mixed.internal:8766", resolver=resolver) is HostKind.REMOTE


def test_unresolvable_host_classifies_remote() -> None:
    def resolver(*_args: object, **_kwargs: object) -> list[tuple]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    assert classify_host("http://does-not-exist.invalid:8766", resolver=resolver) is HostKind.REMOTE


def test_empty_host_classifies_remote() -> None:
    assert classify_host("") is HostKind.REMOTE


# ============================================================================
# Flow selection
# ============================================================================


def test_remote_host_selects_device_by_default() -> None:
    assert choose_flow(REMOTE_HOST) is AuthFlow.DEVICE


def test_local_host_selects_loopback_by_default() -> None:
    assert choose_flow(LOCAL_HOST) is AuthFlow.LOOPBACK


def test_loopback_flag_forces_loopback_on_remote_host() -> None:
    assert (
        choose_flow(REMOTE_HOST, force_loopback=True) is AuthFlow.LOOPBACK
    )


def test_device_flag_forces_device_on_local_host() -> None:
    assert choose_flow(LOCAL_HOST, force_device=True) is AuthFlow.DEVICE


def test_both_flags_are_rejected() -> None:
    with pytest.raises(AuthError) as excinfo:
        choose_flow(LOCAL_HOST, force_loopback=True, force_device=True)
    assert "--loopback" in str(excinfo.value)
    assert "--device" in str(excinfo.value)
    assert excinfo.value.exit_code == 2


# ============================================================================
# Command wiring
# ============================================================================


def _record_flows(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    called: list[str] = []

    def fake_pkce(config: CliConfig, **_kwargs: object) -> Credential:
        called.append("pkce")
        return Credential(access_token=SECRET_KEY)

    def fake_device(config: CliConfig, **_kwargs: object) -> Credential:
        called.append("device")
        return Credential(access_token=SECRET_KEY)

    monkeypatch.setattr(auth_command, "login_with_pkce", fake_pkce)
    monkeypatch.setattr(auth_command, "login_with_device", fake_device)
    return called


def _login_args(*, device: bool = False, loopback: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        auth_command="login", device=device, loopback=loopback, timeout=5.0
    )


def test_login_command_uses_device_for_a_remote_host_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = _record_flows(monkeypatch)
    code = auth_command.run(_login_args(), _config(tmp_path, REMOTE_HOST))
    assert code == 0
    assert called == ["device"]


def test_login_command_uses_loopback_for_a_local_host_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = _record_flows(monkeypatch)
    code = auth_command.run(_login_args(), _config(tmp_path, LOCAL_HOST))
    assert code == 0
    assert called == ["pkce"]


def test_loopback_flag_wins_on_a_remote_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = _record_flows(monkeypatch)
    code = auth_command.run(
        _login_args(loopback=True), _config(tmp_path, REMOTE_HOST)
    )
    assert code == 0
    assert called == ["pkce"]


def test_device_flag_wins_on_a_local_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = _record_flows(monkeypatch)
    code = auth_command.run(
        _login_args(device=True), _config(tmp_path, LOCAL_HOST)
    )
    assert code == 0
    assert called == ["device"]


def test_parser_exposes_mutually_exclusive_flow_flags() -> None:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    auth_command.add_parser(subparsers)

    assert parser.parse_args(["auth", "login"]).loopback is False
    assert parser.parse_args(["auth", "login", "--loopback"]).loopback is True
    assert parser.parse_args(["auth", "login", "--device"]).device is True
    with pytest.raises(SystemExit):
        parser.parse_args(["auth", "login", "--loopback", "--device"])


# ============================================================================
# Explicit loopback failure
# ============================================================================


def test_bind_failure_names_the_remote_remedy_and_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _RefusingServer:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("address already in use")

    monkeypatch.setattr(auth_module, "_CallbackServer", _RefusingServer)
    device_calls: list[str] = []

    def fake_device(config: CliConfig, **_kwargs: object) -> Credential:
        device_calls.append("device")
        return Credential(access_token=SECRET_KEY)

    monkeypatch.setattr(auth_command, "login_with_device", fake_device)

    # The loopback flow itself is left real so the listener refusal is what
    # the command hits; only the device flow is recorded.
    with pytest.raises(LoopbackBindError) as excinfo:
        auth_command.run(
            _login_args(loopback=True), _config(tmp_path, REMOTE_HOST)
        )

    message = str(excinfo.value)
    assert "different machines" in message
    assert "--device" in message
    # The program must not trade the chosen flow for the other one.
    assert device_calls == []


# ============================================================================
# Device flow: print first, browser best-effort second
# ============================================================================


def test_device_flow_prints_url_and_code_before_any_browser_attempt(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, LOCAL_HOST)
    events: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        return httpx.Response(200, json=_token_payload())

    credential = login_with_device(
        config,
        client=_client(config, handler),
        sleep=lambda _seconds: None,
        say=lambda message: events.append(("say", message)),
        open_browser=lambda url: bool(events.append(("browser", url))) or True,
    )

    assert credential.access_token == SECRET_KEY
    browser_indices = [i for i, (kind, _) in enumerate(events) if kind == "browser"]
    assert browser_indices, "the browser hook should have been attempted"
    printed_before = [message for kind, message in events[: browser_indices[0]] if kind == "say"]
    printed = "\n".join(printed_before)
    assert "ABCD-EFGH" in printed
    assert "http://127.0.0.1:8766/api/auth/cli/device" in printed
    assert SECRET_KEY not in printed


def test_device_browser_attempt_is_best_effort(tmp_path: Path) -> None:
    config = _config(tmp_path, LOCAL_HOST)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        return httpx.Response(200, json=_token_payload())

    def exploding_browser(_url: str) -> bool:
        raise RuntimeError("no display available")

    credential = login_with_device(
        config,
        client=_client(config, handler),
        sleep=lambda _seconds: None,
        say=lambda _message: None,
        open_browser=exploding_browser,
    )

    assert credential.access_token == SECRET_KEY
