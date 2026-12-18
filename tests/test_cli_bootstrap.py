"""Tests for remote bootstrap and doctor (``lucent.cli.bootstrap``).

Covers the behavioral contract that makes provisioning safe to run on a real
machine:

* the plan is printed and confirmation is required — non-interactive runs must
  pass ``--yes``, and a decline changes nothing;
* the credential file is written atomically at 0600 and the mode is re-checked
  with ``stat`` (an existing 0644 file is fixed or refused, never trusted);
* a second run is idempotent — an existing remote is not registered twice and a
  working credential file is not silently overwritten;
* the adoption path (``--remote-id/--token``) makes no registration request at
  all, so it works when the controller cannot be reached;
* a 403 on registration names the ``CLI_ALLOWED_ROUTES`` deployment gap;
* doctor returns distinct verdicts for a misconfiguration, an unreachable
  controller, a stopped agent, and a healthy-idle remote, with mocked probes;
* the doctor probe is non-mutating (no claim/heartbeat), the token never lands
  in output, and non-TTY output contains no ANSI escapes.

No network, no database, no real remote is provisioned.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shlex
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from lucent.cli import bootstrap as bootstrap_lib
from lucent.cli.client import (
    ApiConnectionError,
    ApiScopeError,
)
from lucent.cli.commands import remote as remote_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import build_parser

REMOTE_ID = "2cd3ec5b-f292-40c9-8dd4-4815d13489c7"
TOKEN = "lr_agent_secret_value_123"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    """Run every test in a throwaway HOME with a fake agent script."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for variable in (
        "LUCENT_REMOTE_ENV",
        "LUCENT_REMOTE_AGENT",
        "LUCENT_REMOTE_PYTHON",
        "LUCENT_REMOTE_TOKEN",
        "LUCENT_REMOTE_ID",
        "LUCENT_CONTROLLER_URL",
        "LUCENT_REMOTE_EXECUTOR",
        "LUCENT_REMOTE_COMMAND",
        "LUCENT_REMOTE_SHELL",
        "LUCENT_REMOTE_HOME",
        "LUCENT_REMOTE_LOG",
        "LUCENT_REMOTE_POLL_SECONDS",
    ):
        monkeypatch.delenv(variable, raising=False)
    agent = home / "lucent_remote_agent.py"
    agent.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    monkeypatch.setenv("LUCENT_REMOTE_AGENT", str(agent))
    monkeypatch.setenv("LUCENT_REMOTE_ENV", str(home / ".lucent-remote.env"))
    return home


def _args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "name": None,
        "description": None,
        "executor": "noop",
        "executor_command": None,
        "shell": None,
        "home": None,
        "remote_id": None,
        "token": None,
        "env_file": None,
        "poll_seconds": 5,
        "log": None,
        "start": False,
        "insecure": False,
        "force": False,
        "yes": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _config(
    *, json_output: bool = False, api_key: str | None = None
) -> CliConfig:
    return CliConfig(
        host="http://test",
        api_key=api_key,
        output="json" if json_output else "human",
    )


class RecordingApi:
    """A FIFO recording stub for the management API."""

    def __init__(
        self,
        get: list[Any] | None = None,
        post: list[Any] | None = None,
    ) -> None:
        self.queues = {"GET": list(get or []), "POST": list(post or [])}
        self.calls: list[dict[str, Any]] = []

    def _next(self, method: str, path: str, payload: dict[str, Any]) -> Any:
        self.calls.append({"method": method, "path": path, **payload})
        queue = self.queues[method]
        if not queue:
            raise AssertionError(f"unexpected {method} {path}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, path: str, *, params: Any = None) -> Any:
        return self._next("GET", path, {"params": params})

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self._next("POST", path, {"json": json})

    def close(self) -> None:
        pass


class RecordingProbe:
    """A recording stand-in for the doctor's HTTP client.

    One instance serves all three doctor clients; the requested path decides
    which mocked answer is returned.
    """

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = dict(answers)
        self.calls: list[tuple[str, str]] = []

    def get(self, path: str, *, params: Any = None) -> Any:
        self.calls.append(("GET", path))
        answer = self.answers.get(path)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise AssertionError(f"unexpected GET {path}")
        return answer

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        self.calls.append(("POST", path))
        raise AssertionError(f"doctor must not POST ({path})")

    def close(self) -> None:
        pass


def _invoke(fn: Any, *args: Any, **kwargs: Any) -> tuple[int, str, str]:
    """Call a command, capturing stdout (human/JSON) and stderr separately."""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    previous = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = stdout_buf, stderr_buf
    try:
        code = fn(*args, out=stdout_buf, **kwargs)
    finally:
        sys.stdout, sys.stderr = previous
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


def _env_path() -> Path:
    return Path(os.environ["LUCENT_REMOTE_ENV"])


def _write_env(**overrides: str) -> Path:
    values = {
        "LUCENT_CONTROLLER_URL": "http://test",
        "LUCENT_REMOTE_ID": REMOTE_ID,
        "LUCENT_REMOTE_TOKEN": TOKEN,
        "LUCENT_REMOTE_EXECUTOR": "noop",
    }
    values.update(overrides)
    path = _env_path()
    bootstrap_lib.write_env_file(path, values)
    return path


def _iso(delta_seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat()


def _remote_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": REMOTE_ID,
        "name": "box",
        "status": "active",
        "last_seen_at": _iso(-10),
        "token": {"expires_at": _iso(30 * 24 * 60 * 60)},
    }
    record.update(overrides)
    return record


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---------------------------------------------------------------------------
# Parser surface
# ---------------------------------------------------------------------------


def test_parser_exposes_bootstrap_and_doctor_additively() -> None:
    parser = build_parser()

    # The sibling actions still parse exactly as before.
    assert parser.parse_args(["remote", "list"]).remote_command == "list"
    assert parser.parse_args(["remote", "requeue", "box", "--yes"]).yes is True

    bootstrap = parser.parse_args(["remote", "bootstrap", "--name", "box"])
    assert bootstrap.remote_command == "bootstrap"
    assert bootstrap.command == "remote"
    assert bootstrap.name == "box"
    assert bootstrap.executor is None
    assert bootstrap.poll_seconds == bootstrap_lib.DEFAULT_POLL_SECONDS

    # A nested option must never clobber the top-level dispatch attribute.
    # `--command` stores as `executor_command` for exactly this reason.
    with_command = parser.parse_args(
        [
            "remote",
            "bootstrap",
            "--name",
            "box",
            "--executor",
            "command",
            "--command",
            '["/bin/true"]',
        ]
    )
    assert with_command.command == "remote"
    assert with_command.executor_command == '["/bin/true"]'

    adopt = parser.parse_args(
        [
            "remote",
            "bootstrap",
            "--remote-id",
            REMOTE_ID,
            "--token",
            TOKEN,
            "--executor",
            "shell",
            "--yes",
        ]
    )
    assert adopt.remote_id == REMOTE_ID
    assert adopt.executor == "shell"

    doctor = parser.parse_args(["remote", "doctor", "--json"])
    assert doctor.remote_command == "doctor"
    assert doctor.json is True


# ---------------------------------------------------------------------------
# Bootstrap: confirmation and plan
# ---------------------------------------------------------------------------


def test_bootstrap_refuses_non_interactive_without_yes() -> None:
    api = RecordingApi()
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=False)

    with pytest.raises(CliError) as excinfo:
        _invoke(
            bootstrap_lib.run_bootstrap,
            args,
            _config(),
            api,
            stdin=io.StringIO(""),
            confirm=None,
        )

    assert excinfo.value.code == "confirmation_required"
    assert excinfo.value.exit_code == 2
    assert not _env_path().exists()
    assert api.calls == []


def test_bootstrap_declining_confirmation_changes_nothing() -> None:
    api = RecordingApi()
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=False)

    with pytest.raises(CliError) as excinfo:
        _invoke(
            bootstrap_lib.run_bootstrap,
            args,
            _config(),
            api,
            stdin=io.StringIO("n\n"),
            confirm=lambda question: False,
        )

    assert excinfo.value.code == "cancelled"
    assert not _env_path().exists()
    assert api.calls == []


def test_bootstrap_prints_every_intended_action_before_asking() -> None:
    api = RecordingApi(
        get=[{"items": [], "total_count": 0}],
        post=[dict(_remote_record(name="box"), token=TOKEN)],
    )
    args = _args(name="box", executor="noop", yes=True)
    _, out, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(api_key="hs_cli"), api
    )

    assert "Verify the agent interpreter" in out
    assert "Use the agent script at" in out
    assert "Register a new remote" in out
    assert "Write the credential file" in out
    assert "Supervision: none" in out


# ---------------------------------------------------------------------------
# Bootstrap: adoption path
# ---------------------------------------------------------------------------


def test_adoption_path_never_calls_the_registration_endpoint() -> None:
    api = RecordingApi()  # any call would raise AssertionError
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)

    code, out, _ = _invoke(
        bootstrap_lib.run_bootstrap,
        args,
        _config(api_key=None),
        api,
        stdin=io.StringIO(""),
    )

    assert code == 0
    assert api.calls == []
    path = _env_path()
    assert _mode(path) == 0o600
    values = bootstrap_lib.read_env_file(path)
    assert values["LUCENT_REMOTE_ID"] == REMOTE_ID
    assert values["LUCENT_REMOTE_TOKEN"] == TOKEN
    assert values["LUCENT_CONTROLLER_URL"] == "http://test"
    assert values["LUCENT_REMOTE_EXECUTOR"] == "noop"
    assert "Adopt the existing remote" in out
    assert TOKEN not in out


def test_adoption_warns_when_the_token_came_from_the_command_line() -> None:
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)
    _, out, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), RecordingApi()
    )

    assert "shell history" in out
    assert "credential file" in out


def test_adoption_second_run_is_a_no_op() -> None:
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)
    api = RecordingApi()

    first_code, _, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), api
    )
    path = _env_path()
    before = path.read_text(encoding="utf-8")
    first_mtime = path.stat().st_mtime_ns

    # Make a rewrite observably different if it happened.
    time.sleep(0.01)
    second_code, out, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), api
    )

    assert first_code == 0
    assert second_code == 0
    assert "Already configured" in out
    assert path.read_text(encoding="utf-8") == before
    assert path.stat().st_mtime_ns == first_mtime
    assert api.calls == []


# ---------------------------------------------------------------------------
# Bootstrap: registration path
# ---------------------------------------------------------------------------


def test_registration_writes_the_token_but_never_prints_it() -> None:
    api = RecordingApi(
        get=[{"items": [], "total_count": 0}],
        post=[dict(_remote_record(name="box"), token=TOKEN)],
    )
    args = _args(name="box", executor="noop", yes=True)

    code, out, _ = _invoke(
        bootstrap_lib.run_bootstrap,
        args,
        _config(api_key="hs_cli"),
        api,
        stdin=io.StringIO(""),
    )

    assert code == 0
    assert api.calls[0]["method"] == "GET"
    assert api.calls[1]["method"] == "POST"
    assert api.calls[1]["path"] == "/api/remotes"
    assert api.calls[1]["json"]["name"] == "box"
    values = bootstrap_lib.read_env_file(_env_path())
    assert values["LUCENT_REMOTE_TOKEN"] == TOKEN
    assert TOKEN not in out
    assert "not printed here" in out


def test_registration_json_output_never_carries_the_token() -> None:
    api = RecordingApi(
        get=[{"items": [], "total_count": 0}],
        post=[dict(_remote_record(name="box"), token=TOKEN)],
    )
    args = _args(name="box", executor="noop", yes=True)

    code, stdout, stderr = _invoke(
        bootstrap_lib.run_bootstrap,
        args,
        _config(json_output=True, api_key="hs_cli"),
        api,
        stdin=io.StringIO(""),
    )

    assert code == 0
    payload = json.loads(stdout)
    assert payload["command"] == "remote"
    assert payload["data"]["mode"] == "register"
    assert payload["data"]["remote_id"] == REMOTE_ID
    assert TOKEN not in stdout
    assert TOKEN not in stderr
    assert "\x1b[" not in stdout
    assert "\x1b[" not in stderr


def test_registration_refuses_to_create_a_duplicate_remote() -> None:
    api = RecordingApi(get=[{"items": [_remote_record(name="box")]}])
    args = _args(name="box", executor="noop", yes=True)

    with pytest.raises(CliError) as excinfo:
        _invoke(
            bootstrap_lib.run_bootstrap,
            args,
            _config(api_key="hs_cli"),
            api,
            stdin=io.StringIO(""),
        )

    assert excinfo.value.code == "remote_exists"
    assert "rotate-token box" in str(excinfo.value)
    assert f"--remote-id {REMOTE_ID}" in str(excinfo.value)
    assert all(call["method"] != "POST" for call in api.calls)
    assert not _env_path().exists()


def test_registration_403_names_the_allowlist_deployment_gap() -> None:
    denied = ApiScopeError(
        "Permission denied (HTTP 403): API key scope 'cli' does not allow this endpoint",
        status_code=403,
        payload={"detail": "API key scope 'cli' does not allow this endpoint"},
    )
    api = RecordingApi(get=[{"items": [], "total_count": 0}], post=[denied])
    args = _args(name="box", executor="noop", yes=True)

    with pytest.raises(CliError) as excinfo:
        _invoke(
            bootstrap_lib.run_bootstrap,
            args,
            _config(api_key="hs_cli"),
            api,
            stdin=io.StringIO(""),
        )

    message = str(excinfo.value)
    assert excinfo.value.code == "scope_gap"
    assert "CLI_ALLOWED_ROUTES" in message
    assert "POST /api/remotes" in message
    assert "allowlist" in message
    assert "adopt an already-registered remote" in message
    assert not _env_path().exists()


def test_registration_requires_a_signed_in_cli() -> None:
    api = RecordingApi()
    args = _args(name="box", executor="noop", yes=True)

    with pytest.raises(CliError) as excinfo:
        _invoke(
            bootstrap_lib.run_bootstrap,
            args,
            _config(api_key=None),
            api,
            stdin=io.StringIO(""),
        )

    assert excinfo.value.code == "not_authenticated"
    assert "--remote-id" in str(excinfo.value)
    assert api.calls == []


def test_register_run_is_idempotent_via_recorded_state() -> None:
    api = RecordingApi(
        get=[{"items": [], "total_count": 0}],
        post=[dict(_remote_record(name="box"), token=TOKEN)],
    )
    args = _args(name="box", executor="noop", yes=True)

    _invoke(
        bootstrap_lib.run_bootstrap,
        args,
        _config(api_key="hs_cli"),
        api,
        stdin=io.StringIO(""),
    )
    before = _env_path().read_text(encoding="utf-8")

    # A second run must not touch the API at all; the queue is already empty.
    code, out, _ = _invoke(
        bootstrap_lib.run_bootstrap,
        args,
        _config(api_key="hs_cli"),
        api,
        stdin=io.StringIO(""),
    )

    assert code == 0
    assert "Already bootstrapped" in out
    assert _env_path().read_text(encoding="utf-8") == before
    assert [call["method"] for call in api.calls] == ["GET", "POST"]


# ---------------------------------------------------------------------------
# Bootstrap: 0600 enforcement
# ---------------------------------------------------------------------------


def test_credential_file_is_0600_and_the_mode_is_stat_verified() -> None:
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)
    _invoke(bootstrap_lib.run_bootstrap, args, _config(), RecordingApi())

    assert _mode(_env_path()) == 0o600
    assert bootstrap_lib.verify_private_mode(_env_path()) == 0o600


def test_verify_private_mode_rejects_a_world_readable_file(tmp_path: Path) -> None:
    path = tmp_path / "creds.env"
    path.write_text("LUCENT_REMOTE_TOKEN=lr_x\n", encoding="utf-8")
    os.chmod(path, 0o644)

    with pytest.raises(CliError) as excinfo:
        bootstrap_lib.verify_private_mode(path)

    assert excinfo.value.code == "insecure_permissions"
    assert "chmod 600" in str(excinfo.value)


def test_writing_an_identical_file_tightens_its_mode() -> None:
    values = {
        "LUCENT_CONTROLLER_URL": "http://test",
        "LUCENT_REMOTE_ID": REMOTE_ID,
        "LUCENT_REMOTE_TOKEN": TOKEN,
        "LUCENT_REMOTE_EXECUTOR": "noop",
    }
    path = _env_path()
    path.write_text(bootstrap_lib.format_env(values), encoding="utf-8")
    os.chmod(path, 0o644)

    status = bootstrap_lib.write_env_file(path, values)

    assert status == "unchanged"
    assert _mode(path) == 0o600


def test_existing_different_token_is_never_overwritten_without_force() -> None:
    path = _env_path()
    bootstrap_lib.write_env_file(
        path,
        {
            "LUCENT_CONTROLLER_URL": "http://test",
            "LUCENT_REMOTE_ID": REMOTE_ID,
            "LUCENT_REMOTE_TOKEN": "lr_previous_token",
            "LUCENT_REMOTE_EXECUTOR": "noop",
        },
    )
    before = path.read_text(encoding="utf-8")
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)

    with pytest.raises(CliError) as excinfo:
        _invoke(bootstrap_lib.run_bootstrap, args, _config(), RecordingApi())

    assert excinfo.value.code == "env_exists"
    assert path.read_text(encoding="utf-8") == before


def test_force_replaces_a_credential_file_and_restores_0600() -> None:
    path = _env_path()
    bootstrap_lib.write_env_file(
        path,
        {
            "LUCENT_CONTROLLER_URL": "http://test",
            "LUCENT_REMOTE_ID": REMOTE_ID,
            "LUCENT_REMOTE_TOKEN": "lr_previous_token",
            "LUCENT_REMOTE_EXECUTOR": "noop",
        },
    )
    os.chmod(path, 0o644)
    args = _args(
        remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True, force=True
    )

    code, _, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), RecordingApi()
    )

    assert code == 0
    assert _mode(path) == 0o600
    assert bootstrap_lib.read_env_file(path)["LUCENT_REMOTE_TOKEN"] == TOKEN


def test_bootstrap_output_has_no_ansi_escapes() -> None:
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)
    _, out, err = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), RecordingApi()
    )

    assert "\x1b[" not in out
    assert "\x1b[" not in err


# ---------------------------------------------------------------------------
# Bootstrap: executor prerequisites
# ---------------------------------------------------------------------------


def test_default_engine_executor_refuses_to_write_when_the_stack_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bootstrap_lib,
        "engine_stack_imports",
        lambda interpreter, timeout=120.0: (
            False,
            "ModuleNotFoundError: No module named 'lucent'",
        ),
    )
    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor=None, yes=True)

    with pytest.raises(CliError) as excinfo:
        _invoke(bootstrap_lib.run_bootstrap, args, _config(), RecordingApi())

    assert excinfo.value.code == "executor_unavailable"
    assert "--executor" in str(excinfo.value)
    assert "engine" in str(excinfo.value)
    assert not _env_path().exists()


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


def _doctor(
    *,
    answers: dict[str, Any],
    config: CliConfig | None = None,
    process_scan: Any = None,
    now: datetime | None = None,
    args: argparse.Namespace | None = None,
) -> tuple[int, str, str, RecordingProbe]:
    probe = RecordingProbe(answers)
    code, out, err = _invoke(
        bootstrap_lib.run_doctor,
        args or argparse.Namespace(env_file=None, insecure=False),
        config or _config(api_key="hs_cli"),
        client_factory=lambda cfg: probe,
        now=now or datetime.now(timezone.utc),
        process_scan=process_scan or (lambda: []),
    )
    return code, out, err, probe


def test_doctor_reports_misconfiguration_for_a_non_agent_token() -> None:
    _write_env(LUCENT_REMOTE_TOKEN="hs_a_normal_api_key")

    code, out, _, probe = _doctor(
        answers={"/api/health": {"status": "healthy"}},
    )

    assert code == 1
    assert "Verdict: MISCONFIGURED" in out
    assert "must be a remote agent key" in out
    # With no valid token there is nothing to probe remotely.
    assert probe.calls == []


def test_doctor_reports_unreachable_controller_distinctly() -> None:
    _write_env()

    code, out, _, probe = _doctor(
        answers={
            "/api/health": ApiConnectionError(
                "Cannot reach Lucent at http://test: connection refused"
            )
        },
    )

    assert code == 1
    assert "Verdict: UNREACHABLE" in out
    assert "did not answer" in out
    assert "VPN" in out
    assert ("GET", "/api/auth/verify") not in probe.calls


def test_doctor_reports_healthy_idle_with_nothing_to_do() -> None:
    _write_env()

    code, out, _, probe = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(last_seen_at=_iso(-10)),
            "/api/auth/verify": {"valid": True},
        },
    )

    assert code == 0
    assert "Verdict: HEALTHY IDLE" in out
    assert "Nothing to do" in out
    assert ("GET", "/api/remotes/" + REMOTE_ID) in probe.calls
    assert ("GET", "/api/auth/verify") in probe.calls
    # The probe must never mutate the remote it is diagnosing.
    assert not any(
        "heartbeat" in path or "claim" in path for _, path in probe.calls
    )


def test_doctor_reports_not_polling_distinctly() -> None:
    _write_env()

    code, out, _, _ = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(
                last_seen_at=_iso(-2 * 60 * 60)
            ),
            "/api/auth/verify": {"valid": True},
        },
        process_scan=lambda: [],
    )

    assert code == 1
    assert "Verdict: NOT POLLING" in out
    assert "2 hours ago" in out
    assert "Start the agent" in out


def test_doctor_token_expiry_is_surfaced_when_metadata_is_readable() -> None:
    _write_env()

    code, out, _, _ = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(
                last_seen_at=_iso(-5),
                token={"expires_at": _iso(-60)},
            ),
            "/api/auth/verify": ApiScopeError(
                "Permission denied (HTTP 403)",
                status_code=403,
                payload={"detail": "API key scope does not allow this endpoint"},
            ),
        },
    )

    assert code == 1
    assert "the token expired" in out
    assert "rotate-token" in out


def test_doctor_passes_when_a_valid_agent_key_gets_the_allowlist_403() -> None:
    _write_env()

    code, out, _, _ = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(last_seen_at=_iso(-5)),
            "/api/auth/verify": ApiScopeError(
                "Permission denied (HTTP 403)",
                status_code=403,
                payload={"detail": "API key scope does not allow this endpoint"},
            ),
        },
    )

    assert code == 0
    assert "authenticated (the agent allowlist rejects non-protocol routes" in out
    assert "Verdict: HEALTHY IDLE" in out


def test_doctor_flags_the_engine_stack_as_its_own_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_env(LUCENT_REMOTE_EXECUTOR="engine")
    monkeypatch.setattr(
        bootstrap_lib,
        "engine_stack_imports",
        lambda interpreter, timeout=120.0: (False, "ModuleNotFoundError: lucent"),
    )

    code, out, _, _ = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(last_seen_at=_iso(-5)),
            "/api/auth/verify": {"valid": True},
        },
    )

    assert code == 1
    assert "Verdict: MISCONFIGURED" in out
    assert "engine: ModuleNotFoundError" in out
    assert "features.remote_engine_session_enabled" in out
    assert "Install Lucent's package" in out


def test_doctor_flags_a_world_readable_credential_file() -> None:
    path = _write_env()
    os.chmod(path, 0o644)

    code, out, _, _ = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(last_seen_at=_iso(-5)),
            "/api/auth/verify": {"valid": True},
        },
    )

    assert code == 1
    assert "mode 0644" in out
    assert "chmod 600" in out
    assert "Verdict: MISCONFIGURED" in out


def test_doctor_without_a_cli_key_uses_local_process_evidence() -> None:
    _write_env()

    code, out, _, probe = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            "/api/auth/verify": {"valid": True},
        },
        config=_config(api_key=None),
        process_scan=lambda: [4242],
    )

    assert code == 0
    assert "local agent process running (pid 4242)" in out
    assert "Verdict: HEALTHY IDLE" in out
    assert not any(path.startswith("/api/remotes/") for _, path in probe.calls)


def test_doctor_json_is_one_document_with_no_token_and_no_ansi() -> None:
    _write_env()

    code, stdout, stderr, _ = _doctor(
        answers={
            "/api/health": {"status": "healthy"},
            f"/api/remotes/{REMOTE_ID}": _remote_record(last_seen_at=_iso(-5)),
            "/api/auth/verify": {"valid": True},
        },
        config=_config(json_output=True, api_key="hs_cli"),
    )

    assert code == 0
    payload = json.loads(stdout)
    assert payload["data"]["verdict"] == "healthy_idle"
    assert payload["data"]["remote_id"] == REMOTE_ID
    names = {check["name"] for check in payload["data"]["checks"]}
    assert {"env_file", "env_values", "token", "polling"} <= names
    assert TOKEN not in stdout
    assert "\x1b[" not in stdout
    assert "\x1b[" not in stderr


# ---------------------------------------------------------------------------
# Wiring through the real command group
# ---------------------------------------------------------------------------


def test_bootstrap_dispatches_through_the_remote_command() -> None:
    api = RecordingApi()
    args = argparse.Namespace(
        remote_command="bootstrap",
        name=None,
        description=None,
        executor="noop",
        executor_command=None,
        shell=None,
        home=None,
        remote_id=REMOTE_ID,
        token=TOKEN,
        env_file=None,
        poll_seconds=5,
        log=None,
        start=False,
        insecure=False,
        force=False,
        yes=True,
        json=False,
    )
    out = io.StringIO()
    code = remote_cmd.run(
        args,
        _config(),
        client=api,
        stdin=io.StringIO(""),
        stdout=out,
    )

    assert code == 0
    assert api.calls == []
    assert _env_path().exists()


# ---------------------------------------------------------------------------
# Agent-script discovery: checkout vs installed distribution
# ---------------------------------------------------------------------------


def _fake_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "lucent_remote_agent.py").write_text(
        "#!/usr/bin/env python3\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


def _fake_installed(tmp_path: Path) -> Path:
    shipped = tmp_path / "site-packages" / "lucent" / "_shipped"
    shipped.mkdir(parents=True)
    agent = shipped / "lucent_remote_agent.py"
    agent.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    return agent


def test_agent_discovery_finds_the_shipped_copy_in_an_installed_distribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shipped = _fake_installed(tmp_path)
    monkeypatch.setattr(bootstrap_lib, "_checkout_starting_points", lambda cwd: [])
    monkeypatch.setattr(
        bootstrap_lib,
        "_installed_agent_locations",
        lambda: [("installed Lucent package", shipped)],
    )
    monkeypatch.setattr(bootstrap_lib.shutil, "which", lambda name: None)

    agent = bootstrap_lib.locate_agent_script({}, cwd=tmp_path)

    assert agent.path == shipped.resolve()
    assert agent.source == "installed Lucent package"
    assert str(shipped) in agent.searched


def test_agent_discovery_prefers_a_checkout_over_an_installed_distribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = _fake_checkout(tmp_path)
    shipped = _fake_installed(tmp_path)
    monkeypatch.setattr(
        bootstrap_lib,
        "_checkout_starting_points",
        lambda cwd: [("repository checkout", checkout)],
    )
    monkeypatch.setattr(
        bootstrap_lib,
        "_installed_agent_locations",
        lambda: [("installed Lucent package", shipped)],
    )
    monkeypatch.setattr(bootstrap_lib.shutil, "which", lambda name: None)

    agent = bootstrap_lib.locate_agent_script({}, cwd=checkout)

    assert agent.path == checkout / "scripts" / "lucent_remote_agent.py"
    assert agent.source == "repository checkout"
    assert agent.path != shipped.resolve()


def test_installed_layout_does_not_use_the_checkout_only_wrapper(
    tmp_path: Path,
) -> None:
    shipped = _fake_installed(tmp_path)
    (shipped.parent / "start_remote_agent.sh").write_text(
        "#!/bin/bash\n", encoding="utf-8"
    )
    installed = bootstrap_lib.AgentScript(shipped, "installed Lucent package")

    assert bootstrap_lib.locate_wrapper(installed) is None

    checkout = _fake_checkout(tmp_path)
    checkout_agent = checkout / "scripts" / "lucent_remote_agent.py"
    (checkout_agent.parent / "start_remote_agent.sh").write_text(
        "#!/bin/bash\n", encoding="utf-8"
    )
    located = bootstrap_lib.locate_wrapper(
        bootstrap_lib.AgentScript(checkout_agent, "repository checkout")
    )
    assert located == checkout_agent.parent / "start_remote_agent.sh"


# ---------------------------------------------------------------------------
# Bootstrap: start command per layout (checkout vs installed vs unresolved)
# ---------------------------------------------------------------------------


class _FakeProcess:
    """Stands in for a spawned agent: tests never start a real process."""

    pid = 4242


def _recording_popen(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, Any]]:
    """Capture the spawned argv instead of executing it."""
    calls: list[dict[str, Any]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        calls.append({"argv": [str(item) for item in argv], **kwargs})
        return _FakeProcess()

    monkeypatch.setattr(bootstrap_lib.subprocess, "Popen", fake_popen)
    return calls


def _forbidden_popen(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("bootstrap started a process it said it would not")

    monkeypatch.setattr(bootstrap_lib.subprocess, "Popen", fake_popen)


def _expected_console_command(
    program: str, *, log_path: Path, poll_seconds: int = 5
) -> str:
    return (
        f"set -a; . {shlex.quote(str(_env_path()))}; set +a; "
        f"nohup {shlex.quote(program)} --poll-seconds {poll_seconds} "
        f">> {shlex.quote(str(log_path))} 2>&1 &"
    )


def test_checkout_layout_still_prefers_the_wrapper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = _fake_checkout(tmp_path)
    agent = checkout / "scripts" / "lucent_remote_agent.py"
    wrapper = checkout / "scripts" / "start_remote_agent.sh"
    wrapper.write_text("#!/bin/bash\n", encoding="utf-8")
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("LUCENT_REMOTE_AGENT", str(agent))

    which_calls: list[str] = []

    def fake_which(name: str) -> str:
        which_calls.append(name)
        return str(tmp_path / "venv-bin" / "lucent-remote-agent")

    monkeypatch.setattr(bootstrap_lib.shutil, "which", fake_which)
    spawned = _recording_popen(monkeypatch)

    args = _args(
        remote_id=REMOTE_ID,
        token=TOKEN,
        executor="noop",
        yes=True,
        start=True,
        log=str(log_path),
    )
    code, stdout, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(json_output=True), RecordingApi()
    )

    assert code == 0
    payload = json.loads(stdout)["data"]
    assert payload["start_launcher"] == "wrapper"
    expected = (
        f"{bootstrap_lib.ENV_PATH_ENV}={shlex.quote(str(_env_path()))} "
        f"{shlex.quote(str(wrapper))} --detach"
    )
    assert payload["start_command"] == expected
    assert "start_remote_agent.sh" in payload["start_command"]
    assert spawned[0]["argv"] == [str(wrapper), "--detach"]
    # A checkout with a wrapper is the first choice: the console script is not
    # even consulted, so development layouts behave exactly as before.
    assert bootstrap_lib.REMOTE_AGENT_CONSOLE_SCRIPT not in which_calls


def test_installed_layout_starts_through_the_console_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shipped = _fake_installed(tmp_path)
    console = tmp_path / "venv-bin" / "lucent-remote-agent"
    console.parent.mkdir()
    console.write_text("#!/bin/sh\n", encoding="utf-8")
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("LUCENT_REMOTE_AGENT", str(shipped))
    monkeypatch.setattr(
        bootstrap_lib.shutil,
        "which",
        lambda name: str(console)
        if name == bootstrap_lib.REMOTE_AGENT_CONSOLE_SCRIPT
        else None,
    )
    spawned = _recording_popen(monkeypatch)

    args = _args(
        remote_id=REMOTE_ID,
        token=TOKEN,
        executor="noop",
        yes=True,
        start=True,
        log=str(log_path),
    )
    code, stdout, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(json_output=True), RecordingApi()
    )

    assert code == 0
    payload = json.loads(stdout)["data"]
    assert payload["agent_script_source"] == "LUCENT_REMOTE_AGENT"
    assert payload["start_launcher"] == "console_script"
    assert payload["started"] is True
    assert payload["pid"] == 4242
    # The emitted command names the installed console script, not the wrapper
    # and not a bare interpreter/script pair.
    assert payload["start_command"] == _expected_console_command(
        str(console), log_path=log_path
    )
    assert "lucent-remote-agent" in payload["start_command"]
    assert "start_remote_agent.sh" not in payload["start_command"]
    # The spawned argv is the console script; nothing runs here, it is recorded.
    assert spawned[0]["argv"] == [str(console), "--poll-seconds", "5"]
    assert spawned[0]["start_new_session"] is True
    assert spawned[0]["env"]["LUCENT_REMOTE_TOKEN"] == TOKEN


def test_installed_layout_prints_the_console_script_without_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shipped = _fake_installed(tmp_path)
    console = tmp_path / "venv-bin" / "lucent-remote-agent"
    console.parent.mkdir()
    console.write_text("#!/bin/sh\n", encoding="utf-8")
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("LUCENT_REMOTE_AGENT", str(shipped))
    monkeypatch.setattr(
        bootstrap_lib.shutil,
        "which",
        lambda name: str(console)
        if name == bootstrap_lib.REMOTE_AGENT_CONSOLE_SCRIPT
        else None,
    )
    _forbidden_popen(monkeypatch)

    args = _args(
        remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True, log=str(log_path)
    )
    code, out, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), RecordingApi()
    )

    assert code == 0
    assert "Start the agent with:" in out
    assert _expected_console_command(str(console), log_path=log_path) in out
    assert "started:" not in out


def test_installed_layout_falls_back_to_the_launcher_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shipped = _fake_installed(tmp_path)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("LUCENT_REMOTE_AGENT", str(shipped))
    monkeypatch.setattr(bootstrap_lib.shutil, "which", lambda name: None)
    spawned = _recording_popen(monkeypatch)

    args = _args(
        remote_id=REMOTE_ID,
        token=TOKEN,
        executor="noop",
        yes=True,
        start=True,
        log=str(log_path),
    )
    code, stdout, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(json_output=True), RecordingApi()
    )

    assert code == 0
    payload = json.loads(stdout)["data"]
    assert payload["start_launcher"] == "launcher_module"
    assert spawned[0]["argv"] == [
        sys.executable,
        "-m",
        bootstrap_lib.REMOTE_AGENT_LAUNCHER_MODULE,
        "--poll-seconds",
        "5",
    ]
    assert payload["start_command"] == (
        f"set -a; . {shlex.quote(str(_env_path()))}; set +a; "
        f"nohup {shlex.quote(sys.executable)} -m "
        f"{bootstrap_lib.REMOTE_AGENT_LAUNCHER_MODULE} --poll-seconds 5 "
        f">> {shlex.quote(str(log_path))} 2>&1 &"
    )


def test_unresolved_layout_prints_the_command_and_reports_not_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shipped = _fake_installed(tmp_path)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("LUCENT_REMOTE_AGENT", str(shipped))
    monkeypatch.setattr(bootstrap_lib.shutil, "which", lambda name: None)
    monkeypatch.setattr(bootstrap_lib, "_launcher_module_available", lambda: False)
    _forbidden_popen(monkeypatch)

    args = _args(
        remote_id=REMOTE_ID,
        token=TOKEN,
        executor="noop",
        yes=True,
        start=True,
        log=str(log_path),
    )
    code, out, _ = _invoke(
        bootstrap_lib.run_bootstrap, args, _config(), RecordingApi()
    )

    assert code == 0
    assert "NOT started" in out
    assert "Start the agent with:" in out
    assert str(shipped) in out
    assert "started:     " not in out
    # The credentials are still written; only the start was skipped.
    path = _env_path()
    assert _mode(path) == 0o600
    assert bootstrap_lib.read_env_file(path)["LUCENT_REMOTE_TOKEN"] == TOKEN
    state = bootstrap_lib.read_state(bootstrap_lib.state_file_path()) or {}
    assert "start_skipped" in (state.get("steps") or [])


def test_bootstrap_still_refuses_clearly_when_no_agent_exists_anywhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("LUCENT_REMOTE_AGENT", raising=False)
    monkeypatch.setattr(bootstrap_lib, "_checkout_starting_points", lambda cwd: [])
    monkeypatch.setattr(bootstrap_lib, "_installed_agent_locations", lambda: [])
    monkeypatch.setattr(bootstrap_lib.shutil, "which", lambda name: None)

    args = _args(remote_id=REMOTE_ID, token=TOKEN, executor="noop", yes=True)
    with pytest.raises(CliError) as excinfo:
        _invoke(bootstrap_lib.run_bootstrap, args, _config(), RecordingApi())

    assert excinfo.value.code == "agent_missing"
    assert "LUCENT_REMOTE_AGENT" in str(excinfo.value)
    assert "Reinstall Lucent" in str(excinfo.value)
    assert not _env_path().exists()
