"""Tests for the CLI authentication client (``auth.py``, ``client.py``).

Everything here runs against a mocked HTTP transport or a real loopback
listener with a simulated browser; no Lucent server is required.

The security-relevant assertions are deliberate:

* the PKCE challenge matches the RFC 7636 Appendix B vector;
* the loopback redirect names ``127.0.0.1`` (never ``localhost``) so an IPv6
  resolution preference cannot strand the browser;
* a browser that never launches, or never returns, produces an explicit error
  naming ``--device`` rather than an automatic downgrade;
* logout never reports a key revoked when the server refused or could not be
  reached;
* the API key never appears in captured human or ``--json`` output.
"""

from __future__ import annotations

import argparse
import http.client
import json
import stat
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from lucent.cli import auth as auth_module
from lucent.cli.auth import (
    AuthError,
    CallbackRejectedError,
    CallbackTimeoutError,
    DeviceFlowError,
    LoopbackBindError,
    clear_api_key,
    code_challenge_s256,
    generate_code_verifier,
    login_with_device,
    login_with_pkce,
    parse_callback_query,
    require_callback_code,
    resolve_verification_uri,
    store_api_key,
)
from lucent.cli.client import (
    ApiAuthError,
    ApiClient,
    ApiError,
    ApiScopeError,
)
from lucent.cli.commands import auth as auth_command
from lucent.cli.config import CliConfig, resolve_config

RFC7636_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
RFC7636_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

SECRET_KEY = "hs_this_must_never_be_printed_1234567890"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for var in (
        "LUCENT_CLI_HOST",
        "LUCENT_CLI_API_KEY",
        "LUCENT_CLI_PROFILE",
        "LUCENT_CLI_OUTPUT",
        "LUCENT_CLI_DEFAULT_AGENT",
        "LUCENT_CLI_DEFAULT_MODEL",
        "LUCENT_CLI_DEFAULT_REMOTE",
    ):
        monkeypatch.delenv(var, raising=False)


def _config(path: Path, **kwargs: object) -> CliConfig:
    kwargs.setdefault("env", {})
    kwargs.setdefault("config_file", path)
    return resolve_config(**kwargs)  # type: ignore[arg-type]


def _client(config: CliConfig, handler, **kwargs: object) -> ApiClient:
    return ApiClient(
        config,
        transport=httpx.MockTransport(handler),
        sleep=lambda _seconds: None,
        **kwargs,  # type: ignore[arg-type]
    )


def _device_start(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "device_code": "device-code-1",
        "user_code": "ABCD-EFGH",
        "verification_uri": "http://127.0.0.1:8766/api/auth/cli/device",
        "expires_in": 600,
        "interval": 5,
    }
    payload.update(overrides)
    return payload


def _token_payload() -> dict[str, object]:
    return {
        "access_token": SECRET_KEY,
        "token_type": "Bearer",
        "expires_in": 7_776_000,
        "scopes": ["cli"],
        "key_name": "cli:tester",
        "organization_id": "org-1",
    }


# ============================================================================
# PKCE primitives
# ============================================================================


def test_pkce_challenge_matches_rfc7636_appendix_b() -> None:
    assert code_challenge_s256(RFC7636_VERIFIER) == RFC7636_CHALLENGE


def test_code_verifier_is_within_rfc_bounds() -> None:
    verifier = generate_code_verifier()
    assert 43 <= len(verifier) <= 128
    assert generate_code_verifier() != verifier


# ============================================================================
# Loopback callback parsing
# ============================================================================


def test_parse_callback_query_extracts_code_and_state() -> None:
    result = parse_callback_query("code=abc%2Fdef&state=xyz")
    assert result.code == "abc/def"
    assert result.state == "xyz"
    assert result.error is None


def test_callback_state_mismatch_is_rejected() -> None:
    result = parse_callback_query("code=abc&state=from-another-login")
    with pytest.raises(CallbackRejectedError) as excinfo:
        require_callback_code(result, expected_state="expected")
    assert "state" in str(excinfo.value).lower()


def test_callback_without_code_is_rejected() -> None:
    result = parse_callback_query("state=expected")
    with pytest.raises(CallbackRejectedError) as excinfo:
        require_callback_code(result, expected_state="expected")
    assert "authorization code" in str(excinfo.value)


def test_browser_access_denied_is_plain_language() -> None:
    result = parse_callback_query("error=access_denied&state=expected")
    with pytest.raises(CallbackRejectedError) as excinfo:
        require_callback_code(result, expected_state="expected")
    message = str(excinfo.value)
    assert "denied" in message.lower()
    assert "access_denied" not in message


# ============================================================================
# PKCE loopback flow
# ============================================================================


def _simulate_browser(url: str, *, state: str | None = None) -> bool:
    """Act like the browser: GET the loopback redirect with a code + state."""
    query = parse_qs(urlsplit(url).query)
    redirect_uri = query["redirect_uri"][0]
    callback_state = state or query["state"][0]
    target = urlsplit(redirect_uri)
    host = target.hostname or "127.0.0.1"
    port = target.port or 80

    def hit() -> None:
        time.sleep(0.02)
        # A browser always asks for the favicon; it must not terminate the wait.
        for path in ("/favicon.ico", f"/callback?code=code-1&state={callback_state}"):
            connection = http.client.HTTPConnection(host, port, timeout=5)
            try:
                connection.request("GET", path)
                connection.getresponse().read()
            finally:
                connection.close()

    threading.Thread(target=hit, daemon=True).start()
    return True


def test_pkce_flow_completes_against_loopback_callback(tmp_path: Path) -> None:
    config = _config(tmp_path / "lucent" / "config.toml")
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/cli/pkce/exchange"
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_token_payload())

    client = _client(config, handler)
    credential = login_with_pkce(
        config,
        client=client,
        timeout=5,
        open_browser=_simulate_browser,
        say=lambda _message: None,
    )

    assert credential.access_token == SECRET_KEY
    assert captured["code"] == "code-1"
    verifier = str(captured["code_verifier"])
    assert 43 <= len(verifier) <= 128
    redirect_uri = str(captured["redirect_uri"])
    assert redirect_uri.startswith("http://127.0.0.1:")
    assert "localhost" not in redirect_uri
    # The key must not leak through a repr.
    assert SECRET_KEY not in repr(credential)


def test_pkce_flow_survives_browser_launch_failure(tmp_path: Path) -> None:
    config = _config(tmp_path / "lucent" / "config.toml")
    messages: list[str] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_token_payload())

    def no_launch(url: str) -> bool:
        _simulate_browser(url)
        return False

    credential = login_with_pkce(
        config,
        client=_client(config, handler),
        timeout=5,
        open_browser=no_launch,
        say=messages.append,
        warn=messages.append,
    )

    assert credential.access_token == SECRET_KEY
    printed = "\n".join(messages)
    assert "http://127.0.0.1:" in printed
    assert "manually" in printed.lower()
    # A missing browser must name the remote remedy, not just hang.
    assert "different machine" in printed.lower()
    assert "--device" in printed


def test_pkce_timeout_names_the_device_flag(tmp_path: Path) -> None:
    config = _config(tmp_path / "lucent" / "config.toml")
    with pytest.raises(CallbackTimeoutError) as excinfo:
        login_with_pkce(
            config,
            timeout=0.2,
            open_browser=lambda _url: True,
            say=lambda _message: None,
        )
    assert "--device" in str(excinfo.value)


def test_loopback_bind_failure_is_reported_explicitly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _RefusingServer:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("address already in use")

    monkeypatch.setattr(auth_module, "_CallbackServer", _RefusingServer)
    config = _config(tmp_path / "lucent" / "config.toml")

    with pytest.raises(LoopbackBindError) as excinfo:
        login_with_pkce(config, timeout=1, say=lambda _message: None)
    message = str(excinfo.value)
    assert "--device" in message
    assert "different machines" in message


# ============================================================================
# HTTP client error translation
# ============================================================================


def test_401_translates_to_login_instruction(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml", host="http://127.0.0.1:8766")
    config = CliConfig(
        host=config.host,
        api_key=SECRET_KEY,
        config_path=config.config_path,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Invalid or expired API key"})

    with pytest.raises(ApiAuthError) as excinfo:
        _client(config, handler).get("/api/chat/sessions")

    message = str(excinfo.value)
    assert "lucent-cli auth login" in message
    assert "Invalid or expired API key" in message
    assert excinfo.value.status_code == 401
    assert SECRET_KEY not in message


def test_403_explains_the_missing_scope(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")
    config = CliConfig(host=config.host, api_key=SECRET_KEY)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"detail": "API key scope 'cli' does not allow this endpoint"},
        )

    with pytest.raises(ApiScopeError) as excinfo:
        _client(config, handler).get("/api/secrets")

    message = str(excinfo.value)
    assert "scope" in message.lower()
    assert "'cli'" in message
    assert excinfo.value.status_code == 403


def test_non_json_error_body_is_handled(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")
    config = CliConfig(host=config.host, api_key=SECRET_KEY)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            text="<html><body>Internal Server Error</body></html>",
            headers={"content-type": "text/html"},
        )

    with pytest.raises(ApiError) as excinfo:
        _client(config, handler).get("/api/health")

    message = str(excinfo.value)
    assert "HTTP 500" in message
    assert "<html>" not in message


def test_plain_text_error_body_is_included(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="  no such\n route  ")

    with pytest.raises(ApiError) as excinfo:
        _client(config, handler).get("/api/nope")
    assert "no such route" in str(excinfo.value)


def test_transient_connection_error_is_retried(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"status": "healthy"})

    client = _client(config, handler, retries=2)
    assert client.get("/api/health") == {"status": "healthy"}
    assert attempts["count"] == 3


def test_client_sends_bearer_token(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")
    config = CliConfig(host=config.host, api_key=SECRET_KEY)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"valid": True})

    _client(config, handler).get("/api/auth/verify")
    assert seen == [f"Bearer {SECRET_KEY}"]


# ============================================================================
# Device flow
# ============================================================================


def test_device_flow_respects_interval_and_doubles_on_slow_down(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")
    sleeps: list[float] = []
    polls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        polls["count"] += 1
        if polls["count"] == 1:
            return httpx.Response(400, json={"error": "slow_down"})
        if polls["count"] == 2:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(200, json=_token_payload())

    credential = login_with_device(
        config,
        client=_client(config, handler),
        sleep=sleeps.append,
        say=lambda _message: None,
    )

    assert credential.access_token == SECRET_KEY
    assert sleeps == [5, 10, 10]
    assert polls["count"] == 3


def test_device_flow_displays_code_and_verification_uri(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")
    lines: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        return httpx.Response(200, json=_token_payload())

    login_with_device(
        config,
        client=_client(config, handler),
        sleep=lambda _seconds: None,
        say=lines.append,
    )

    printed = "\n".join(lines)
    assert "ABCD-EFGH" in printed
    assert "http://127.0.0.1:8766/api/auth/cli/device" in printed
    assert SECRET_KEY not in printed


def test_device_access_denied_is_plain_language(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        return httpx.Response(400, json={"error": "access_denied"})

    with pytest.raises(DeviceFlowError) as excinfo:
        login_with_device(
            config,
            client=_client(config, handler),
            sleep=lambda _seconds: None,
            say=lambda _message: None,
            max_polls=1,
        )
    message = str(excinfo.value)
    assert "denied" in message.lower()
    assert "access_denied" not in message


def test_device_expiry_is_plain_language(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        return httpx.Response(400, json={"error": "expired_token"})

    with pytest.raises(DeviceFlowError) as excinfo:
        login_with_device(
            config,
            client=_client(config, handler),
            sleep=lambda _seconds: None,
            say=lambda _message: None,
            max_polls=1,
        )
    message = str(excinfo.value)
    assert "expired" in message.lower()
    assert "expired_token" not in message


# ---------------------------------------------------------------------------
# Verification URL provenance
# ---------------------------------------------------------------------------


def test_verification_uri_overrides_a_loopback_advertisement_for_remote_host(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "config.toml", host="http://10.0.0.5:8766")

    resolved = resolve_verification_uri(
        config, "http://127.0.0.1:8766/api/auth/cli/device"
    )

    assert resolved == "http://10.0.0.5:8766/api/auth/cli/device"


def test_verification_uri_keeps_a_configured_public_origin(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml", host="http://10.0.0.5:8766")

    advertised = "https://lucent.example.com/api/auth/cli/device"
    assert resolve_verification_uri(config, advertised) == advertised


def test_verification_uri_keeps_loopback_for_a_local_host(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml", host="http://127.0.0.1:8766")

    advertised = "http://localhost:8766/api/auth/cli/device"
    assert resolve_verification_uri(config, advertised) == advertised


def test_device_flow_prints_the_resolved_verification_uri(tmp_path: Path) -> None:
    config = _config(tmp_path / "config.toml", host="http://10.0.0.5:8766")
    lines: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            # A container/proxy rewrite that would be unusable in a browser.
            return httpx.Response(
                200,
                json=_device_start(
                    verification_uri="http://127.0.0.1:8766/api/auth/cli/device"
                ),
            )
        return httpx.Response(200, json=_token_payload())

    login_with_device(
        config,
        client=_client(config, handler),
        sleep=lambda _seconds: None,
        say=lines.append,
    )

    printed = "\n".join(lines)
    assert "http://10.0.0.5:8766/api/auth/cli/device" in printed
    assert "http://127.0.0.1:8766/api/auth/cli/device" not in printed


# ============================================================================
# Credential storage
# ============================================================================


def test_store_api_key_creates_private_file(tmp_path: Path) -> None:
    path = tmp_path / "lucent" / "config.toml"
    config = _config(path)

    written = store_api_key(config, SECRET_KEY)

    assert written == path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert resolve_config(env={}, config_file=path).api_key == SECRET_KEY
    assert SECRET_KEY not in repr(config)


def test_store_api_key_updates_named_profile_and_preserves_content(tmp_path: Path) -> None:
    path = tmp_path / "lucent" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[profiles.work]\nhost = "http://work:9999"\n', encoding="utf-8")

    config = _config(path, profile="work")
    store_api_key(config, SECRET_KEY)

    text = path.read_text(encoding="utf-8")
    assert '[profiles.work]' in text
    assert 'host = "http://work:9999"' in text
    assert '# output = "human"' not in text  # the file was not replaced by the template
    assert resolve_config(env={}, config_file=path, profile="work").api_key == SECRET_KEY
    # A profile-less read must not pick up the work profile's key.
    assert resolve_config(env={}, config_file=path).api_key is None


def test_store_api_key_handles_header_without_trailing_newline(tmp_path: Path) -> None:
    path = tmp_path / "lucent" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text("[profiles.work]", encoding="utf-8")

    store_api_key(_config(path, profile="work"), SECRET_KEY)

    text = path.read_text(encoding="utf-8")
    assert "[profiles.work]\napi_key = " in text
    assert resolve_config(env={}, config_file=path, profile="work").api_key == SECRET_KEY


def test_clear_api_key_removes_only_the_active_profile(tmp_path: Path) -> None:
    path = tmp_path / "lucent" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        '[profiles.work]\nhost = "http://work:9999"\n\n'
        '[profiles.home]\nhost = "http://home:9999"\n',
        encoding="utf-8",
    )
    store_api_key(_config(path, profile="work"), "hs_work_key")

    removed = clear_api_key(_config(path, profile="work"))

    assert removed is True
    assert resolve_config(env={}, config_file=path, profile="work").api_key is None
    text = path.read_text(encoding="utf-8")
    assert 'host = "http://work:9999"' in text
    assert "[profiles.home]" in text


def test_clear_api_key_returns_false_when_nothing_stored(tmp_path: Path) -> None:
    path = tmp_path / "lucent" / "config.toml"
    assert clear_api_key(_config(path)) is False


# ============================================================================
# Commands
# ============================================================================


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    auth_command.add_parser(subparsers)
    return parser


def test_parser_defaults_to_pkce_and_accepts_device() -> None:
    parser = _parser()

    default_args = parser.parse_args(["auth", "login"])
    assert default_args.auth_command == "login"
    assert default_args.device is False

    device_args = parser.parse_args(["auth", "login", "--device"])
    assert device_args.device is True


def test_login_command_defaults_to_pkce_and_stores_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lucent" / "config.toml"
    config = _config(path, json_output=True)
    args = argparse.Namespace(
        auth_command="login", device=False, timeout=5.0
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/cli/pkce/exchange"
        return httpx.Response(200, json=_token_payload())

    code = auth_command.run(
        args,
        config,
        client=_client(config, handler),
        open_browser=_simulate_browser,
    )

    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["data"]["method"] == "pkce"
    assert SECRET_KEY not in json.dumps(payload)
    assert SECRET_KEY not in captured.err
    assert resolve_config(env={}, config_file=path).api_key == SECRET_KEY


def test_login_device_output_never_contains_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lucent" / "config.toml"
    config = _config(path, json_output=True)
    args = argparse.Namespace(auth_command="login", device=True, timeout=5.0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/cli/device":
            return httpx.Response(200, json=_device_start())
        return httpx.Response(200, json=_token_payload())

    code = auth_command.run(
        args,
        config,
        client=_client(config, handler),
        sleep=lambda _seconds: None,
    )

    captured = capsys.readouterr()
    assert code == 0
    assert SECRET_KEY not in captured.out
    assert SECRET_KEY not in captured.err
    payload = json.loads(captured.out)
    assert payload["data"]["method"] == "device"


def test_status_reports_state_without_leaking_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lucent" / "config.toml"
    config = CliConfig(
        host="http://127.0.0.1:8766",
        api_key=SECRET_KEY,
        profile="default",
        output="json",
        config_path=path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(200, json={"status": "healthy"})
        if request.url.path == "/api/auth/verify":
            return httpx.Response(200, json={"valid": True})
        if request.url.path == "/api/users/me":
            return httpx.Response(
                403,
                json={"detail": "API key scope 'cli' does not allow this endpoint"},
            )
        return httpx.Response(404, json={"detail": "not found"})

    code = auth_command.run(
        argparse.Namespace(auth_command="status"),
        config,
        client=_client(config, handler),
    )

    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    data = payload["data"]
    assert data["host"] == "http://127.0.0.1:8766"
    assert data["profile"] == "default"
    assert data["api_key_configured"] is True
    assert data["scope"] == "cli"
    assert data["server"] == {"reachable": True, "status": "healthy", "error": None}
    assert data["key_valid"] is True
    assert data["identity"] is None
    assert "unavailable" in (data["identity_error"] or "")
    assert SECRET_KEY not in captured.out
    assert SECRET_KEY not in captured.err


def test_status_without_a_key_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = CliConfig(
        host="http://127.0.0.1:8766",
        api_key=None,
        output="json",
        config_path=tmp_path / "config.toml",
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "healthy"})

    code = auth_command.run(
        argparse.Namespace(auth_command="status"),
        config,
        client=_client(config, handler),
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["data"]["api_key_configured"] is False
    assert payload["data"]["key_valid"] is None


def test_logout_revokes_then_clears(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lucent" / "config.toml"
    config = _config(path)
    store_api_key(config, SECRET_KEY)
    active = _config(path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, json={"revoked": True})

    code = auth_command.run(
        argparse.Namespace(auth_command="logout"),
        active,
        client=_client(active, handler),
    )

    captured = capsys.readouterr()
    assert code == 0
    assert seen == ["POST /api/auth/cli/revoke"]
    assert resolve_config(env={}, config_file=path).api_key is None
    assert "revoked" in captured.out
    assert SECRET_KEY not in captured.out
    assert SECRET_KEY not in captured.err


def test_logout_refuses_to_clear_when_server_cannot_revoke(
    tmp_path: Path,
) -> None:
    path = tmp_path / "lucent" / "config.toml"
    store_api_key(_config(path), SECRET_KEY)
    active = _config(path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    with pytest.raises(AuthError) as excinfo:
        auth_command.run(
            argparse.Namespace(auth_command="logout"),
            active,
            client=_client(active, handler),
        )

    message = str(excinfo.value)
    assert "NOT removed" in message
    assert "/api/auth/cli/revoke" in message
    # The key is still there: logout must not claim success.
    assert resolve_config(env={}, config_file=path).api_key == SECRET_KEY


def test_logout_clears_a_key_the_server_already_rejects(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lucent" / "config.toml"
    store_api_key(_config(path), SECRET_KEY)
    active = _config(path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Invalid or expired API key"})

    code = auth_command.run(
        argparse.Namespace(auth_command="logout"),
        active,
        client=_client(active, handler),
    )

    assert code == 0
    assert resolve_config(env={}, config_file=path).api_key is None
    assert "already invalid" in capsys.readouterr().out


def test_logout_connection_failure_keeps_the_key(tmp_path: Path) -> None:
    path = tmp_path / "lucent" / "config.toml"
    store_api_key(_config(path), SECRET_KEY)
    active = _config(path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(AuthError) as excinfo:
        auth_command.run(
            argparse.Namespace(auth_command="logout"),
            active,
            client=_client(active, handler),
        )

    assert "NOT removed" in str(excinfo.value)
    assert resolve_config(env={}, config_file=path).api_key == SECRET_KEY
