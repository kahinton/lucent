"""Tests for the remote-environment CLI surface (``lucent-cli remote``).

Covers:

* auto-discovery convention (``add_parser`` + ``run``) and registry wiring;
* argument parsing for every action;
* a never-connected remote rendering distinctly from an active one, and an
  expired token being surfaced prominently rather than buried;
* revocation confirmation (non-TTY refusal, explicit decline, ``--yes``) and
  the exact PATCH that revokes;
* the one-time ``lr_`` token appearing exactly once in human output and never
  in ``--json``;
* the 403 allowlist-gap diagnostic naming the missing method/path instead of a
  generic permission error;
* ``use`` / ``default`` persisting ``default_remote`` into the existing config
  file, and ``status`` falling back to it;
* the empty-list guidance, requeue counts, and zero ANSI escapes in non-TTY
  output;
* the hard boundary that ``claim`` and ``heartbeat`` are never called.

The HTTP layer is mocked with a recording stub; no network and no database.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from lucent.cli.client import ApiScopeError
from lucent.cli.commands import remote as remote_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import _PARSER_FACTORIES, COMMANDS

ACTIVE_ID = "11111111-1111-4111-8111-111111111111"
NEVER_ID = "22222222-2222-4222-8222-222222222222"
STALE_ID = "33333333-3333-4333-8333-333333333333"
REVOKED_ID = "44444444-4444-4444-8444-444444444444"
TOKEN = "lr_one_time_secret_token_value"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _iso(delta_seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat()


def _remote(
    name: str = "kyles-macbook",
    *,
    remote_id: str = ACTIVE_ID,
    token_expires_in: float | None = 30 * 24 * 60 * 60,
    **extra: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": remote_id,
        "name": name,
        "description": "MacBook executor for repo work",
        "status": "active",
        "capabilities": {"executor": "engine", "executors": ["engine", "shell"]},
        "last_seen_at": _iso(-30),
        "created_at": _iso(-7 * 24 * 60 * 60),
        "updated_at": _iso(-30),
        "token": {
            "expires_at": (
                _iso(token_expires_in) if token_expires_in is not None else None
            ),
            "last_used_at": _iso(-60),
            "use_count": 4,
        },
    }
    base.update(extra)
    return base


def _list_payload(*remotes: dict[str, Any]) -> dict[str, Any]:
    return {"items": list(remotes), "total_count": len(remotes)}


def _config(
    json_output: bool = False,
    *,
    default_remote: str | None = None,
    profile: str | None = None,
    config_path: Path | None = None,
) -> CliConfig:
    return CliConfig(
        host="http://test",
        api_key="hs_test",
        default_remote=default_remote,
        output="json" if json_output else "human",
        profile=profile,
        config_path=config_path,
    )


def _parser(module: Any) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command")
    module.add_parser(subparsers)
    return parser


def _parse(module: Any, group: str, *argv: str) -> argparse.Namespace:
    return _parser(module).parse_args([group, *argv])


class StubApi:
    """A recording stand-in for :class:`ApiClient`, FIFO per HTTP method."""

    def __init__(self, responses: dict[str, list[Any]] | None = None) -> None:
        self.responses = {
            method: list(payloads) for method, payloads in (responses or {}).items()
        }
        self.calls: list[dict[str, Any]] = []

    def _call(self, method: str, path: str, payload: dict[str, Any]) -> Any:
        self.calls.append({"method": method, "path": path, **payload})
        queue = self.responses.get(method) or []
        if not queue:
            raise AssertionError(f"unexpected {method} {path}")
        return queue.pop(0)

    def get(self, path: str, *, params: Any = None) -> Any:
        return self._call("GET", path, {"params": params})

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self._call("POST", path, {"json": json})

    def patch(self, path: str, *, json: Any = None) -> Any:
        return self._call("PATCH", path, {"json": json})

    def delete(self, path: str) -> Any:  # pragma: no cover - never used here
        return self._call("DELETE", path, {})

    def close(self) -> None:
        pass


class ScopeDeniedApi:
    """Serves reads, then raises a 403 on the denied write verb."""

    def __init__(self, *, deny: str, remotes: list[dict[str, Any]] | None = None) -> None:
        self.deny = deny
        self.remotes = remotes or []
        self.calls: list[dict[str, Any]] = []

    def get(self, path: str, *, params: Any = None) -> Any:
        self.calls.append({"method": "GET", "path": path, "params": params})
        return _list_payload(*self.remotes)

    def _denied(self, method: str, path: str, payload: Any) -> Any:
        self.calls.append({"method": method, "path": path, "json": payload})
        raise ApiScopeError(
            "API key scope 'cli' does not allow this endpoint",
            status_code=403,
            error_code="forbidden",
        )

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self._denied("POST", path, json)

    def patch(self, path: str, *, json: Any = None) -> Any:
        return self._denied("PATCH", path, json)

    def close(self) -> None:
        pass


def _run(
    argv: list[str],
    *,
    api: Any,
    config: CliConfig | None = None,
    stdin: io.StringIO | None = None,
    confirm: Any = None,
) -> tuple[int, str]:
    out = io.StringIO()
    # ``--json`` is written through the package-level ``emit_json`` helper,
    # which targets ``sys.stdout`` rather than the injected stream. Redirect it
    # for the duration so one helper serves both output modes.
    original_stdout = sys.stdout
    sys.stdout = out
    try:
        code = remote_cmd.run(
            _parse(remote_cmd, "remote", *argv),
            config if config is not None else _config(),
            client=api,
            stdin=stdin if stdin is not None else io.StringIO(""),
            stdout=out,
            confirm=confirm,
        )
    finally:
        sys.stdout = original_stdout
    return code, out.getvalue()


def _json_payload(output: str) -> dict[str, Any]:
    lines = [line for line in output.splitlines() if line.strip()]
    assert len(lines) == 1, output
    return json.loads(lines[0])


# ---------------------------------------------------------------------------
# Discovery and parsing
# ---------------------------------------------------------------------------


def test_module_follows_the_discovery_convention() -> None:
    assert callable(remote_cmd.add_parser)
    assert callable(remote_cmd.run)
    assert COMMANDS["remote"] is remote_cmd.run
    assert _PARSER_FACTORIES["remote"] is remote_cmd.add_parser


def test_parser_covers_every_action() -> None:
    assert _parse(remote_cmd, "remote", "list").remote_command == "list"
    assert _parse(remote_cmd, "remote", "list", "--all").all is True

    status = _parse(remote_cmd, "remote", "status")
    assert status.name is None
    assert _parse(remote_cmd, "remote", "status", "box").name == "box"

    add = _parse(remote_cmd, "remote", "add", "box", "--description", "mac")
    assert add.name == "box"
    assert add.description == "mac"

    assert _parse(remote_cmd, "remote", "use", "box").name == "box"
    assert _parse(remote_cmd, "remote", "default").name is None
    assert _parse(remote_cmd, "remote", "default", "box").name == "box"

    remove = _parse(remote_cmd, "remote", "remove", "box", "--yes")
    assert remove.name == "box"
    assert remove.yes is True

    assert _parse(remote_cmd, "remote", "rotate-token", "box").name == "box"

    requeue = _parse(remote_cmd, "remote", "requeue", "box", "--yes")
    assert requeue.name == "box"
    assert requeue.yes is True


def test_an_action_is_required() -> None:
    with pytest.raises(SystemExit):
        _parse(remote_cmd, "remote")


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def test_list_marks_never_seen_and_expired_token_prominently() -> None:
    active = _remote("active-box", remote_id=ACTIVE_ID)
    ghost = _remote(
        "ghost-box",
        remote_id=NEVER_ID,
        last_seen_at=None,
        token_expires_in=-2 * 24 * 60 * 60,
    )
    api = StubApi({"GET": [_list_payload(active, ghost)]})

    code, out = _run(["list"], api=api)

    assert code == 0
    assert "NEVER CONNECTED" in out
    assert "last polled" in out
    assert "EXPIRED" in out
    assert "rotate-token ghost-box" in out
    # The two last-seen renderings must not look alike.
    never_line = next(line for line in out.splitlines() if "ghost-box" in line)
    active_line = next(line for line in out.splitlines() if "active-box" in line)
    assert never_line != active_line
    assert "\x1b[" not in out


def test_list_shows_executor_and_capabilities() -> None:
    api = StubApi({"GET": [_list_payload(_remote())]})
    code, out = _run(["list"], api=api)

    assert code == 0
    assert "executor:  engine" in out
    assert "executors engine, shell" in out


def test_list_empty_explains_how_to_add_a_remote() -> None:
    api = StubApi({"GET": [_list_payload()]})
    code, out = _run(["list"], api=api)

    assert code == 0
    assert "No remote instances" in out
    assert "remote add" in out


def test_list_json_is_stable_and_never_carries_token_material() -> None:
    remote = _remote("active-box")
    remote["token"] = {**remote["token"], "secret": TOKEN}
    api = StubApi({"GET": [_list_payload(remote)]})

    code, out = _run(["list"], api=api, config=_config(json_output=True))
    payload = _json_payload(out)

    assert code == 0
    assert payload["ok"] is True
    item = payload["data"]["items"][0]
    assert set(item) == {
        "id",
        "name",
        "description",
        "status",
        "capabilities",
        "executor",
        "last_seen_at",
        "never_seen",
        "token_expires_at",
        "targetable",
    }
    assert item["never_seen"] is False
    assert item["targetable"] is True
    assert item["token_expires_at"] is not None
    assert TOKEN not in out
    assert "lr_" not in out


def test_list_hides_revoked_unless_all_is_passed() -> None:
    api = StubApi({"GET": [_list_payload(_remote())]})
    _run(["list", "--all"], api=api)
    assert api.calls[0]["params"] == {"include_revoked": "true"}

    api = StubApi({"GET": [_list_payload(_remote())]})
    _run(["list"], api=api)
    assert api.calls[0]["params"] is None


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_never_seen_says_it_is_not_polling() -> None:
    api = StubApi({"GET": [_list_payload(_remote("ghost", last_seen_at=None))]})
    code, out = _run(["status", "ghost"], api=api)

    assert code == 0
    assert "NEVER CONNECTED" in out
    assert "Never connected" in out
    assert "queue" in out
    assert "\x1b[" not in out


def test_status_three_days_stale_says_not_polling_in_plain_language() -> None:
    old = _remote("old-box", last_seen_at=_iso(-3 * 24 * 60 * 60))
    api = StubApi({"GET": [_list_payload(old)]})
    code, out = _run(["status", "old-box"], api=api)

    assert code == 0
    assert "Not polling" in out
    assert "3 days" in out
    assert "queuing" in out


def test_status_recently_seen_is_healthy() -> None:
    api = StubApi({"GET": [_list_payload(_remote("good-box", last_seen_at=_iso(-20)))]})
    code, out = _run(["status", "good-box"], api=api)

    assert code == 0
    assert "Healthy" in out
    assert "last polled" in out


def test_status_disabled_and_revoked_are_explained() -> None:
    disabled = _remote("off-box", status="disabled")
    api = StubApi({"GET": [_list_payload(disabled)]})
    _, out = _run(["status", "off-box"], api=api)
    assert "Disabled" in out
    assert "cannot claim" in out

    revoked = _remote("dead-box", remote_id=REVOKED_ID, status="revoked")
    api = StubApi({"GET": [_list_payload(revoked)]})
    _, out = _run(["status", "dead-box"], api=api)
    assert "Revoked" in out
    assert "terminal" in out
    assert "not targetable" in out


def test_status_surfaces_an_expired_token_prominently() -> None:
    remote = _remote("expired-box", token_expires_in=-3 * 24 * 60 * 60)
    api = StubApi({"GET": [_list_payload(remote)]})
    code, out = _run(["status", "expired-box"], api=api)

    assert code == 0
    assert "EXPIRED" in out
    assert "rotate-token expired-box" in out
    assert "silently" in out


def test_status_defaults_to_the_configured_default_remote() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))]})
    code, out = _run(
        ["status"], api=api, config=_config(default_remote="box")
    )

    assert code == 0
    assert "Remote: box" in out


def test_status_without_a_name_or_default_is_a_usage_error() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as caught:
        _run(["status"], api=api)

    assert caught.value.exit_code == 2
    assert "default remote" in str(caught.value)
    assert api.calls == []


def test_status_unknown_name_lists_what_is_available() -> None:
    api = StubApi({"GET": [_list_payload(_remote("known-box"))]})
    with pytest.raises(CliError) as caught:
        _run(["status", "typo-box"], api=api)

    assert caught.value.code == "remote_not_found"
    assert "known-box" in str(caught.value)


def test_status_name_matching_is_case_insensitive_but_reports_exact() -> None:
    api = StubApi({"GET": [_list_payload(_remote("Kyles-MacBook"))]})
    code, out = _run(["status", "kyles-macbook"], api=api)

    assert code == 0
    assert "Remote: Kyles-MacBook" in out


def test_status_json_shape() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))]})
    code, out = _run(["status", "box"], api=api, config=_config(json_output=True))
    payload = _json_payload(out)

    assert code == 0
    data = payload["data"]
    assert data["remote"]["name"] == "box"
    assert data["remote"]["targetable"] is True
    assert "Healthy" in data["assessment"]
    assert data["token"]["expired"] is False


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


def test_add_shows_the_token_exactly_once_with_a_warning() -> None:
    created = _remote("new-box", remote_id=NEVER_ID, last_seen_at=None)
    created["token"] = TOKEN
    api = StubApi({"POST": [created]})

    code, out = _run(
        ["add", "new-box", "--description", "mac mini"], api=api
    )

    assert code == 0
    assert out.count(TOKEN) == 1
    assert "shown once" in out
    assert "NEVER be shown again" in out
    assert "rotate-token new-box" in out
    assert "\x1b[" not in out
    assert api.calls[0]["method"] == "POST"
    assert api.calls[0]["path"] == "/api/remotes"
    assert api.calls[0]["json"] == {
        "name": "new-box",
        "description": "mac mini",
    }


def test_add_json_never_contains_the_token() -> None:
    created = _remote("new-box", remote_id=NEVER_ID, last_seen_at=None)
    created["token"] = TOKEN
    api = StubApi({"POST": [created]})

    code, out = _run(["add", "new-box"], api=api, config=_config(json_output=True))
    payload = _json_payload(out)

    assert code == 0
    assert TOKEN not in out
    assert "lr_" not in out
    data = payload["data"]
    assert data["token_issued"] is True
    assert data["token_shown"] is False
    assert data["remote"]["name"] == "new-box"
    assert "token" not in data["remote"]


def test_add_without_a_returned_token_is_an_honest_error() -> None:
    created = _remote("new-box", remote_id=NEVER_ID, last_seen_at=None)
    created.pop("token")
    api = StubApi({"POST": [created]})

    with pytest.raises(CliError) as caught:
        _run(["add", "new-box"], api=api)

    assert caught.value.code == "token_missing"
    assert "rotate-token" in str(caught.value)


# ---------------------------------------------------------------------------
# 403 allowlist-gap diagnostics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "deny", "route"),
    [
        (["add", "box"], "POST", "POST /api/remotes"),
        (["rotate-token", "box"], "POST", "POST /api/remotes/{remote_id}/rotate-token"),
        (["requeue", "box", "--yes"], "POST", "POST /api/remotes/{remote_id}/requeue-tasks"),
        (["remove", "box", "--yes"], "PATCH", "PATCH /api/remotes/{remote_id}"),
    ],
)
def test_403_names_the_missing_allowlist_entry(
    argv: list[str], deny: str, route: str
) -> None:
    api = ScopeDeniedApi(deny=deny, remotes=[_remote("box")])

    with pytest.raises(CliError) as caught:
        _run(argv, api=api)

    message = str(caught.value)
    assert caught.value.code == "scope_gap"
    assert route in message
    assert "`cli`" in message
    assert "allowlist update may not be deployed" in message
    assert "CLI_ALLOWED_ROUTES" in message


def test_403_from_a_non_owner_names_the_role_not_the_allowlist() -> None:
    class OwnerOnlyApi(ScopeDeniedApi):
        def _denied(self, method: str, path: str, payload: Any) -> Any:
            self.calls.append({"method": method, "path": path, "json": payload})
            detail = "Only organization owners can manage remote instances"
            raise ApiScopeError(
                f"Permission denied (HTTP 403): {detail}.",
                status_code=403,
                error_code="forbidden",
                payload={"detail": detail},
            )

    with pytest.raises(CliError) as caught:
        _run(["add", "box"], api=OwnerOnlyApi(deny="POST"))

    message = str(caught.value)
    assert caught.value.code == "forbidden"
    assert "organization owner" in message
    assert "allowlist" not in message


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


def test_remove_confirmation_names_what_stops_working() -> None:
    api = StubApi(
        {
            "GET": [_list_payload(_remote("box"))],
            "PATCH": [_remote("box", status="revoked")],
        }
    )
    questions: list[str] = []

    code, out = _run(
        ["remove", "box"], api=api, confirm=lambda question: questions.append(question) or True
    )

    assert code == 0
    question = questions[0]
    assert "Revoke remote 'box'" in question
    assert "401" in question
    assert "pinned" in question
    assert "terminal" in question
    assert api.calls[-1]["method"] == "PATCH"
    assert api.calls[-1]["path"] == f"/api/remotes/{ACTIVE_ID}"
    assert api.calls[-1]["json"] == {"status": "revoked"}
    assert "Revoked remote" in out
    assert "requeue box" in out


def test_remove_refuses_without_a_terminal() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    with pytest.raises(CliError) as caught:
        _run(["remove", "box"], api=api, stdin=io.StringIO(""))

    assert caught.value.exit_code == 2
    assert caught.value.code == "confirmation_required"
    assert not any(call["method"] == "PATCH" for call in api.calls)


def test_remove_declined_sends_no_patch() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    with pytest.raises(CliError) as caught:
        _run(["remove", "box"], api=api, confirm=lambda question: False)

    assert caught.value.exit_code == 1
    assert caught.value.code == "cancelled"
    assert "untouched" in str(caught.value)
    assert not any(call["method"] == "PATCH" for call in api.calls)


def test_remove_yes_skips_the_prompt() -> None:
    api = StubApi(
        {
            "GET": [_list_payload(_remote("box"))],
            "PATCH": [_remote("box", status="revoked")],
        }
    )

    code, _ = _run(["remove", "box", "--yes"], api=api, stdin=io.StringIO(""))
    assert code == 0
    assert any(call["method"] == "PATCH" for call in api.calls)


def test_remove_already_revoked_is_a_no_op() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box", status="revoked"))]})

    code, out = _run(["remove", "box", "--yes"], api=api)

    assert code == 0
    assert "already revoked" in out
    assert not any(call["method"] == "PATCH" for call in api.calls)


# ---------------------------------------------------------------------------
# rotate-token
# ---------------------------------------------------------------------------


def test_rotate_shows_the_new_token_once_and_warns_the_old_one_is_dead() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))], "POST": [{"token": TOKEN}]})

    code, out = _run(["rotate-token", "box"], api=api)

    assert code == 0
    assert out.count(TOKEN) == 1
    assert "shown once" in out
    assert "previous token is now DEAD" in out
    assert "401" in out
    assert "restart it" in out
    assert api.calls[-1]["method"] == "POST"
    assert api.calls[-1]["path"] == f"/api/remotes/{ACTIVE_ID}/rotate-token"


def test_rotate_json_never_contains_the_token() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))], "POST": [{"token": TOKEN}]})

    code, out = _run(
        ["rotate-token", "box"], api=api, config=_config(json_output=True)
    )
    payload = _json_payload(out)

    assert code == 0
    assert TOKEN not in out
    assert payload["data"]["token_issued"] is True
    assert payload["data"]["previous_token_revoked"] is True


def test_rotate_on_a_revoked_remote_is_refused() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box", status="revoked"))]})

    with pytest.raises(CliError) as caught:
        _run(["rotate-token", "box"], api=api)

    assert caught.value.code == "remote_revoked"


# ---------------------------------------------------------------------------
# requeue
# ---------------------------------------------------------------------------


def test_requeue_confirms_and_reports_both_counts() -> None:
    api = StubApi(
        {
            "GET": [_list_payload(_remote("box"))],
            "POST": [{"requeued": 3, "released_claims": 1}],
        }
    )
    questions: list[str] = []

    code, out = _run(
        ["requeue", "box"],
        api=api,
        confirm=lambda question: questions.append(question) or True,
    )

    assert code == 0
    assert "pinned" in questions[0]
    assert "duplicated" in questions[0]
    assert "tasks released to local dispatch: 3" in out
    assert "claimed tasks released:          1" in out
    assert api.calls[-1]["path"] == f"/api/remotes/{ACTIVE_ID}/requeue-tasks"


def test_requeue_refuses_without_a_terminal() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    with pytest.raises(CliError) as caught:
        _run(["requeue", "box"], api=api, stdin=io.StringIO(""))

    assert caught.value.code == "confirmation_required"
    assert not any(call["method"] == "POST" for call in api.calls)


def test_requeue_with_nothing_to_do_says_so() -> None:
    api = StubApi(
        {
            "GET": [_list_payload(_remote("box"))],
            "POST": [{"requeued": 0, "released_claims": 0}],
        }
    )

    code, out = _run(["requeue", "box", "--yes"], api=api)
    assert code == 0
    assert "No tasks needed requeuing" in out


# ---------------------------------------------------------------------------
# use / default — config persistence
# ---------------------------------------------------------------------------


def _write_config(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def test_use_writes_default_remote_into_the_selected_profile(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write_config(
        path,
        'default_profile = "work"\n\n'
        "[profiles.work]\n"
        'host = "http://test"\n'
        'api_key = "hs_test"\n',
    )
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, out = _run(
        ["use", "box"],
        api=api,
        config=_config(profile="work", config_path=path),
    )

    assert code == 0
    assert "Default remote" in out
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["profiles"]["work"]["default_remote"] == "box"
    # Unrelated credential content survives the edit.
    assert data["profiles"]["work"]["api_key"] == "hs_test"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_use_preserves_an_inline_comment_on_the_replaced_key(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write_config(
        path,
        'default_profile = "work"\n\n'
        "[profiles.work]\n"
        'host = "http://test"\n'
        'default_remote = "old-box"  # chosen deliberately\n',
    )
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, _ = _run(
        ["use", "box"], api=api, config=_config(profile="work", config_path=path)
    )

    assert code == 0
    text = path.read_text(encoding="utf-8")
    assert 'default_remote = "box"  # chosen deliberately' in text
    assert tomllib.loads(text)["profiles"]["work"]["default_remote"] == "box"


def test_use_writes_a_flat_default_when_no_profile_is_selected(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write_config(path, '# flat config\nhost = "http://test"\n')
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, _ = _run(["use", "box"], api=api, config=_config(config_path=path))

    assert code == 0
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["default_remote"] == "box"
    # The comment is preserved (no TOML round-trip).
    assert "# flat config" in path.read_text(encoding="utf-8")


def test_use_creates_a_missing_config_file(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "config.toml"
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, _ = _run(["use", "box"], api=api, config=_config(config_path=path))

    assert code == 0
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert tomllib.loads(path.read_text(encoding="utf-8"))["default_remote"] == "box"


def test_use_rejects_an_unknown_remote_without_touching_the_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    original = 'host = "http://test"\n'
    _write_config(path, original)
    api = StubApi({"GET": [_list_payload(_remote("known-box"))]})

    with pytest.raises(CliError):
        _run(["use", "typo"], api=api, config=_config(config_path=path))

    assert path.read_text(encoding="utf-8") == original


def test_use_refuses_a_revoked_remote(tmp_path: Path) -> None:
    api = StubApi({"GET": [_list_payload(_remote("box", status="revoked"))]})

    with pytest.raises(CliError) as caught:
        _run(
            ["use", "box"],
            api=api,
            config=_config(config_path=tmp_path / "config.toml"),
        )

    assert caught.value.code == "remote_revoked"


def test_default_without_a_name_reports_the_configured_remote() -> None:
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, out = _run(["default"], api=api, config=_config(default_remote="box"))

    assert code == 0
    assert "Default remote: box" in out
    assert "targetable" in out


def test_default_without_a_name_and_none_configured_explains_the_fix() -> None:
    api = StubApi({})
    code, out = _run(["default"], api=api)

    assert code == 0
    assert "No default remote" in out
    assert "remote use" in out
    assert api.calls == []


def test_default_with_a_name_sets_it(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write_config(path, 'host = "http://test"\n')
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, out = _run(
        ["default", "box"], api=api, config=_config(config_path=path)
    )

    assert code == 0
    assert "Default remote" in out
    assert tomllib.loads(path.read_text(encoding="utf-8"))["default_remote"] == "box"


def test_use_json_reports_the_path_and_profile(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write_config(path, 'default_profile = "work"\n[profiles.work]\nhost = "http://test"\n')
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, out = _run(
        ["use", "box"],
        api=api,
        config=_config(json_output=True, profile="work", config_path=path),
    )
    payload = _json_payload(out)

    assert code == 0
    data = payload["data"]
    assert data["default_remote"] == "box"
    assert data["profile"] == "work"
    assert data["config_path"] == str(path)


def test_use_warns_when_the_environment_overrides_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LUCENT_CLI_DEFAULT_REMOTE", "other-box")
    path = tmp_path / "config.toml"
    _write_config(path, 'host = "http://test"\n')
    api = StubApi({"GET": [_list_payload(_remote("box"))]})

    code, out = _run(["use", "box"], api=api, config=_config(config_path=path))

    assert code == 0
    assert "LUCENT_CLI_DEFAULT_REMOTE" in out
    assert "takes precedence" in out


# ---------------------------------------------------------------------------
# Protocol boundary
# ---------------------------------------------------------------------------


def test_no_command_ever_calls_claim_or_heartbeat(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    _write_config(path, 'host = "http://test"\n')
    calls: list[str] = []

    class Recording(StubApi):
        pass

    def scenario(responses: dict[str, list[Any]], argv: list[str]) -> None:
        api = Recording(responses)
        try:
            _run(
                argv,
                api=api,
                config=_config(config_path=path),
                confirm=lambda question: True,
            )
        finally:
            calls.extend(call["path"] for call in api.calls)

    scenario({"GET": [_list_payload(_remote("box"))]}, ["list"])
    scenario({"GET": [_list_payload(_remote("box"))]}, ["status", "box"])
    scenario({"POST": [dict(_remote("new"), token=TOKEN)]}, ["add", "new"])
    scenario({"GET": [_list_payload(_remote("box"))]}, ["use", "box"])
    scenario(
        {
            "GET": [_list_payload(_remote("box"))],
            "PATCH": [_remote("box", status="revoked")],
        },
        ["remove", "box", "--yes"],
    )
    scenario(
        {"GET": [_list_payload(_remote("box"))], "POST": [{"token": TOKEN}]},
        ["rotate-token", "box"],
    )
    scenario(
        {
            "GET": [_list_payload(_remote("box"))],
            "POST": [{"requeued": 1, "released_claims": 0}],
        },
        ["requeue", "box", "--yes"],
    )

    assert calls
    assert not any("/claim" in path or "/heartbeat" in path for path in calls)
