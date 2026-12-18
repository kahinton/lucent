"""Turn settings in the CLI: reasoning effort and tool approval.

Two claims are pinned here. First, the settings are first-class: they can be
set from a slash command or a flag, they are visible in the toolbar, and a
chosen value persists as a profile default that a fresh config load sees. The
reasoning picker's list is never a literal — it is the ``reasoning_efforts``
the server reports for the model in use.

Second, autonomy stays fail-closed: ``autopilot`` announces what it means when
selected, and a non-TTY or ``--json`` run refuses any mode other than ``ask``
instead of letting tools run with nobody there to approve them.
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from lucent.cli.commands import chat as chat_command
from lucent.cli.commands.chat import (
    ChatApi,
    _reasoning_levels,
    _settings_writer,
    resolve_turn_settings,
)
from lucent.cli.config import (
    CliConfig,
    resolve_config,
    save_profile_default,
)
from lucent.cli.errors import CliError, ConfigError
from lucent.cli.prompt import HINT, SLASH_COMMANDS, Status, toolbar_text
from lucent.cli.render import Renderer
from lucent.cli.repl import (
    COMMAND_TABLE,
    HELP_COMMANDS,
    Repl,
    help_text,
)

# ---------------------------------------------------------------------------
# Helpers and fakes
# ---------------------------------------------------------------------------


class FakeApi:
    """Transport double: slash commands never submit, but a turn may."""

    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []

    def submit_turn(self, **kwargs: Any):
        self.submitted.append(kwargs)
        return iter([])

    def resume_turn(self, **kwargs: Any):
        return iter([])

    def cancel_turn(self, turn_id: str) -> None:
        pass

    def create_session(self, **kwargs: Any) -> Any:
        return {"id": "created-1"}

    def get_turn(self, session_id: str) -> None:
        return None

    def list_sessions(self, **kwargs: Any) -> Any:
        return {"items": []}


class Lines:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)

    def __call__(self) -> str:
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


class PickerSession:
    """A stand-in for ``lucent.cli.prompt.InteractiveSession``."""

    def __init__(self, lines: list[str], choices: list[str | None] = ()) -> None:
        self.lines = list(lines)
        self.choices = list(choices)
        self.statuses: list[dict[str, Any]] = []
        self.offered: list[list[tuple[str, str]]] = []
        self.picks: list[str] = []
        self.currents: list[str | None] = []

    def read(self, state: Any) -> str:
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)

    def set_status(self, **fields: Any) -> None:
        self.statuses.append(dict(fields))

    def pick(
        self,
        command: str,
        candidates: Any,
        *,
        message: str = "",
        current: str | None = None,
    ) -> str | None:
        self.picks.append(command)
        self.currents.append(current)
        self.offered.append([(candidate.value, candidate.label) for candidate in candidates])
        if not self.choices:
            return None
        return self.choices.pop(0)

    def save_history(self) -> None:
        pass


def chat_api(handler) -> ChatApi:
    return ChatApi(
        CliConfig(host="http://test", api_key="hs_test"),
        transport=httpx.MockTransport(handler),
    )


def make_repl(
    *,
    api: Any = None,
    lines: list[str],
    **kwargs: Any,
) -> tuple[Repl, io.StringIO, io.StringIO]:
    out = io.StringIO()
    err = io.StringIO()
    repl = Repl(
        api=api or FakeApi(),
        session_id="sess-1",
        renderer=Renderer(out, color=False, width=0, interactive=False),
        out=out,
        err=err,
        input_fn=Lines(lines),
        interactive=False,
        enable_history=False,
        **kwargs,
    )
    return repl, out, err


def picking_repl(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lines: list[str],
    choices: list[str | None],
    api: Any = None,
    **kwargs: Any,
) -> tuple[Repl, io.StringIO, PickerSession]:
    import lucent.cli.prompt as prompt_module

    recording = PickerSession(lines, choices=choices)
    monkeypatch.setattr(prompt_module, "build_session", lambda **kw: recording)
    out = io.StringIO()
    repl = Repl(
        api=api or FakeApi(),
        session_id="sess-1",
        renderer=Renderer(out, color=False, width=0, interactive=True),
        out=out,
        err=io.StringIO(),
        interactive=True,
        enable_history=False,
        **kwargs,
    )
    return repl, out, recording


def models_payload() -> dict[str, Any]:
    """Distinctive levels, so a passing test cannot be a hardcoded default."""
    return {
        "default": "m1",
        "models": [
            {"id": "m1", "name": "Model One", "reasoning_efforts": ["sparse", "dense"]},
            {"id": "m2", "name": "Model Two", "reasoning_efforts": ["oddlevel"]},
            {"id": "m3", "name": "Plain", "reasoning_efforts": []},
        ],
    }


# ---------------------------------------------------------------------------
# Picker lists come from the live server
# ---------------------------------------------------------------------------


def test_reasoning_levels_are_read_from_the_model_endpoint() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json=models_payload())

    api = chat_api(handler)

    # The explicit model's own list, not a literal and not another model's.
    assert _reasoning_levels(api, "m2") == ["oddlevel"]
    assert _reasoning_levels(api, "m1") == ["sparse", "dense"]
    # With no model chosen, the server's reported default decides — never
    # "the first model in the list by accident".
    assert _reasoning_levels(api, None) == ["sparse", "dense"]
    # A model that reports none has none; nothing is invented.
    assert _reasoning_levels(api, "m3") == []
    assert _reasoning_levels(api, "not-listed") == []
    assert seen["path"] == "/api/chat/models"


def test_bare_reasoning_picker_offers_only_the_server_levels(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=models_payload())

    api = chat_api(handler)
    loader = chat_command._reasoning_loader(api)
    repl, out, recording = picking_repl(
        monkeypatch,
        api=FakeApi(),
        lines=["/model m2", "/reasoning", "/quit"],
        choices=["oddlevel"],
        reasoning_effort="sparse",
        reasoning_loader=loader,
    )

    assert repl.run() == 0
    assert recording.offered == [[("oddlevel", "oddlevel")]]
    # The row already in force is the one the picker starts on.
    assert recording.currents == ["sparse"]
    assert repl.reasoning_effort == "oddlevel"
    assert "reasoning -> oddlevel" in out.getvalue()


def test_picker_highlights_the_current_value(monkeypatch) -> None:
    from prompt_toolkit.completion import Completion

    import lucent.cli.prompt as prompt_module

    class _State:
        def __init__(self) -> None:
            self.completions = [Completion("low"), Completion("high")]
            self.complete_index: int | None = None

        def go_to_index(self, index: int) -> None:
            self.complete_index = index

    class _Buffer:
        def __init__(self) -> None:
            self.complete_state = _State()

        def start_completion(self, select_first: bool = False) -> None:
            pass

    class _App:
        def __init__(self) -> None:
            self.current_buffer = _Buffer()
            self.invalidated = 0

        def invalidate(self) -> None:
            self.invalidated += 1

    app = _App()
    monkeypatch.setattr("prompt_toolkit.application.get_app", lambda: app)

    prompt_module._open_completion_menu("high")
    assert app.current_buffer.complete_state.complete_index == 1
    assert app.invalidated == 1

    # A current value the model no longer offers highlights nothing.
    app.current_buffer.complete_state.complete_index = None
    prompt_module._open_completion_menu("gone")
    assert app.current_buffer.complete_state.complete_index is None


def test_reasoning_rejects_a_level_the_model_does_not_report() -> None:
    repl, out, _ = make_repl(
        lines=["/reasoning medium", "/quit"],
        reasoning_loader=lambda model: ["low", "high"],
    )

    assert repl.run() == 0
    assert repl.reasoning_effort is None
    text = out.getvalue()
    assert "unknown level 'medium'" in text
    assert "low, high" in text


def test_approval_picker_offers_the_server_modes_and_confirms_autopilot(
    monkeypatch,
) -> None:
    repl, out, recording = picking_repl(
        monkeypatch,
        lines=["/approval", "/quit"],
        choices=["autopilot"],
        approval_modes=("auto", "ask", "autopilot"),
    )

    assert repl.run() == 0
    assert recording.offered == [[("auto", "auto"), ("ask", "ask"), ("autopilot", "autopilot")]]
    assert repl.tool_approval_mode == "autopilot"
    assert "without prompting" in out.getvalue()


def test_approval_modes_are_the_server_constant_not_a_second_copy() -> None:
    from lucent.llm.tool_approval import APPROVAL_MODES

    assert chat_command.server_approval_modes() == tuple(APPROVAL_MODES)


# ---------------------------------------------------------------------------
# Persistence and precedence
# ---------------------------------------------------------------------------


def test_a_slash_command_persists_a_profile_default_that_survives_a_reload(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'default_profile = "work"\n'
        "\n"
        "[profiles.work]\n"
        'host = "http://127.0.0.1:8766"\n'
        'api_key = "hs_secret"\n'
        'default_model = "m1"\n',
        encoding="utf-8",
    )
    os.chmod(path, 0o644)  # a loose mode must be tightened, not trusted

    config = resolve_config(profile="work", config_file=path, env={})
    repl, _out, _err = make_repl(
        lines=["/reasoning dense", "/approval autopilot", "/quit"],
        reasoning_loader=lambda model: ["sparse", "dense"],
        approval_modes=("auto", "ask", "autopilot"),
        settings_writer=_settings_writer(config),
    )

    assert repl.run() == 0
    assert repl.reasoning_effort == "dense"
    assert repl.tool_approval_mode == "autopilot"

    assert (path.stat().st_mode & 0o777) == 0o600
    fresh = resolve_config(profile="work", config_file=path, env={})
    assert fresh.default_reasoning_effort == "dense"
    assert fresh.default_approval_mode == "autopilot"
    # Everything already in the profile is still there.
    assert fresh.default_model == "m1"
    assert fresh.api_key == "hs_secret"


def test_flat_defaults_are_written_at_the_top_level(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('host = "http://127.0.0.1:8766"\n', encoding="utf-8")

    config = resolve_config(config_file=path, env={})
    assert config.profile is None

    save_profile_default(
        "default_approval_mode", "ask", profile=config.profile, path=config.config_path
    )

    fresh = resolve_config(config_file=path, env={})
    assert fresh.default_approval_mode == "ask"
    assert fresh.host == "http://127.0.0.1:8766"


def test_persisting_refuses_keys_outside_the_turn_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[profiles.default]\nhost = \"http://x\"\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        save_profile_default("api_key", "hs_stolen", profile="default", path=path)


def test_precedence_is_flag_then_profile_then_server_default() -> None:
    config = CliConfig(
        default_reasoning_effort="from-profile",
        default_approval_mode="auto",
    )
    flagged = argparse.Namespace(reasoning="from-flag", approval="autopilot", tool_approval=None)
    assert resolve_turn_settings(flagged, config) == ("from-flag", "autopilot")

    unflagged = argparse.Namespace(reasoning=None, approval=None, tool_approval=None)
    assert resolve_turn_settings(unflagged, config) == ("from-profile", "auto")

    # Nothing set anywhere: reasoning defers to the server, approval keeps the
    # CLI's answerable baseline rather than the server's permissive default.
    assert resolve_turn_settings(unflagged, CliConfig()) == (None, "ask")


def test_a_slash_command_overrides_the_starting_values_for_the_session() -> None:
    written: list[tuple[str, str]] = []
    repl, out, _ = make_repl(
        lines=["/reasoning dense", "/approval autopilot", "/quit"],
        reasoning_effort="sparse",
        tool_approval_mode="ask",
        reasoning_loader=lambda model: ["sparse", "dense"],
        approval_modes=("auto", "ask", "autopilot"),
        settings_writer=lambda kind, value: written.append((kind, value)),
    )

    assert repl.run() == 0
    assert (repl.reasoning_effort, repl.tool_approval_mode) == ("dense", "autopilot")
    assert written == [("reasoning", "dense"), ("approval", "autopilot")]
    assert "without prompting" in out.getvalue()


def test_chat_run_passes_the_flags_into_the_session(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeRepl:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def run(self) -> int:
            return 0

    class _FakeChatApi:
        def __init__(self, _config: Any) -> None:
            pass

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_exc: Any) -> None:
            pass

    monkeypatch.setattr(chat_command, "ChatApi", _FakeChatApi)
    monkeypatch.setattr(chat_command, "Repl", _FakeRepl)
    monkeypatch.setattr(chat_command, "resolve_session", lambda *a, **k: "session-1")
    monkeypatch.setattr(chat_command, "_stdin_is_tty", lambda: True)

    args = argparse.Namespace(
        message=[],
        model=None,
        agent=None,
        session=None,
        new=False,
        last=False,
        reasoning="dense",
        approval="auto",
        tool_approval=None,
        no_color=True,
    )
    assert chat_command.run(args, CliConfig(host="http://testserver")) == 0
    assert captured["reasoning_effort"] == "dense"
    assert captured["tool_approval_mode"] == "auto"
    assert captured["approval_modes"] == chat_command.server_approval_modes()
    assert callable(captured["reasoning_loader"])
    assert callable(captured["settings_writer"])


def test_chat_parser_exposes_the_reasoning_and_approval_flags() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    chat_command.add_parser(subparsers)

    args = parser.parse_args(
        ["chat", "--reasoning", "dense", "--approval", "ask", "hello"]
    )
    assert args.reasoning == "dense"
    assert args.approval == "ask"
    assert args.message == ["hello"]


# ---------------------------------------------------------------------------
# Non-interactive fail-closed
# ---------------------------------------------------------------------------


def _run_args(**overrides: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        "message": ["hello"],
        "model": None,
        "agent": None,
        "session": None,
        "new": False,
        "last": False,
        "reasoning": None,
        "approval": None,
        "tool_approval": None,
        "no_color": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_autopilot_is_refused_without_a_tty(monkeypatch) -> None:
    monkeypatch.setattr(chat_command, "_stdin_is_tty", lambda: False)

    with pytest.raises(CliError) as excinfo:
        chat_command.run(
            _run_args(approval="autopilot"),
            CliConfig(host="http://testserver"),
        )

    message = str(excinfo.value)
    assert "without a terminal" in message
    assert "--approval ask" in message
    assert excinfo.value.code == "unattended_approval"


def test_auto_is_refused_in_a_json_run_even_on_a_tty(monkeypatch) -> None:
    monkeypatch.setattr(chat_command, "_stdin_is_tty", lambda: True)

    with pytest.raises(CliError):
        chat_command.run(
            _run_args(approval="auto"),
            CliConfig(host="http://testserver", output="json"),
        )


def test_ask_is_allowed_without_a_tty(monkeypatch) -> None:
    """The safe mode is the one an unattended run may use."""
    monkeypatch.setattr(chat_command, "_stdin_is_tty", lambda: False)
    monkeypatch.setattr(chat_command, "ChatApi", _EnteredApi)
    monkeypatch.setattr(chat_command, "Repl", _NoopRepl)
    monkeypatch.setattr(chat_command, "resolve_session", lambda *a, **k: "session-1")

    assert (
        chat_command.run(_run_args(approval="ask"), CliConfig(host="http://testserver"))
        == 0
    )


class _EnteredApi:
    def __init__(self, _config: Any) -> None:
        pass

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_exc: Any) -> None:
        pass


class _NoopRepl:
    def __init__(self, **kwargs: Any) -> None:
        pass

    def run(self) -> int:
        return 0

    def run_once(self, text: str) -> int:
        return 0


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


def test_toolbar_shows_reasoning_and_approval_beside_the_identity_facts() -> None:
    status = Status(
        agent="dev",
        model="m1",
        session_id="0123456789abcdef",
        reasoning="dense",
        approval="ask",
    )

    wide = toolbar_text(status, width=200)
    for fact in (
        "agent dev",
        "model m1",
        "session 01234567",
        "reasoning dense",
        "approval ask",
    ):
        assert fact in wide
    assert wide.endswith(HINT)

    at_eighty = toolbar_text(status, width=80)
    assert "reasoning dense" in at_eighty
    assert "approval ask" in at_eighty
    assert len(at_eighty) <= 80
    # The hint yields first; the facts are what survive.
    assert HINT not in at_eighty


def test_toolbar_drops_identity_labels_before_losing_the_turn_settings() -> None:
    status = Status(
        agent="dev",
        model="m1",
        session_id="0123456789abcdef",
        reasoning="dense",
        approval="ask",
    )
    labelled = toolbar_text(status, width=200)
    compact = toolbar_text(status, width=60)

    assert len(compact) < len(labelled)
    assert "reasoning dense" in compact
    assert "approval ask" in compact
    assert "agent dev" not in compact


def test_setting_a_turn_option_repaints_the_toolbar(monkeypatch) -> None:
    repl, _out, recording = picking_repl(
        monkeypatch,
        lines=["/reasoning", "/quit"],
        choices=["dense"],
        reasoning_loader=lambda model: ["sparse", "dense"],
        tool_approval_mode="ask",
    )

    assert repl.run() == 0
    assert any(fields.get("reasoning") == "dense" for fields in recording.statuses)
    assert any(fields.get("approval") == "ask" for fields in recording.statuses)


# ---------------------------------------------------------------------------
# The commands sit with the existing ones
# ---------------------------------------------------------------------------


def test_reasoning_and_approval_sit_beside_model_and_agent() -> None:
    names = [command.name for command in COMMAND_TABLE]
    assert (
        names.index("/model")
        < names.index("/reasoning")
        < names.index("/approval")
        < names.index("/session")
    )
    assert {"/reasoning", "/approval"} <= HELP_COMMANDS
    assert set(SLASH_COMMANDS) == set(HELP_COMMANDS)

    text = help_text()
    assert "/reasoning [level]" in text
    assert "/approval [mode]" in text


# ---------------------------------------------------------------------------
# Wire contract
# ---------------------------------------------------------------------------


def test_submit_turn_sends_reasoning_effort_and_approval_mode() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"")

    api = chat_api(handler)
    list(
        api.submit_turn(
            session_id="sess-1",
            text="hello",
            reasoning_effort="dense",
            tool_approval_mode="ask",
        )
    )

    assert seen["body"]["reasoning_effort"] == "dense"
    assert seen["body"]["tool_approval_mode"] == "ask"
    assert seen["body"]["session_id"] == "sess-1"
