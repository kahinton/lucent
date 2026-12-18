"""Tests for the bare-slash-command pickers.

A bare ``/agent``, ``/model`` or ``/session`` must open an inline menu instead
of printing the current value. The pieces that can be checked without a
terminal are checked here directly: the candidate lists are built from the
endpoints a ``cli``-scoped key may read, labels hide long ids behind short
ones, and the menu accepts the highlighted row on Enter and cancels on
Escape.

The one claim that only exists once something paints it — that typing
``/agent`` in a real terminal shows the live names and that arrow-down + Enter
selects one — is driven through a pseudo terminal at the bottom of this file,
together with a non-TTY ``--json`` run proving machine output stays one clean
JSON object per line with no ANSI.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent, Completion
from prompt_toolkit.document import Document

from lucent.cli.commands.chat import ChatApi, _pick_candidates
from lucent.cli.config import CliConfig
from lucent.cli.prompt import (
    HINT,
    Candidate,
    SlashCommandCompleter,
    Status,
    build_pick_key_bindings,
    toolbar_text,
)
from lucent.cli.render import BANNER_AFFORDANCE
from lucent.cli.repl import COMMAND_TABLE, help_text as repl_help_text

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeApp:
    is_running = True

    def __init__(self) -> None:
        self.exit_result: Any = "not-called"

    def invalidate(self) -> None:
        pass

    def exit(self, result: Any = None, **kwargs: Any) -> None:
        self.exit_result = result


class FakeEvent:
    def __init__(self, buffer: Buffer, app: FakeApp) -> None:
        self.current_buffer = buffer
        self.app = app


def handler_for(key: str):
    for binding in build_pick_key_bindings().bindings:
        if len(binding.keys) == 1 and binding.keys[0].value == key:
            return binding.handler
    raise AssertionError(f"no picker key binding for {key!r}")


ENTER = "c-m"


def menu_buffer(text: str, values: list[str]) -> Buffer:
    """A buffer with a picker menu open and nothing highlighted yet."""
    buffer = Buffer()
    buffer.text = text
    buffer.cursor_position = len(text)
    buffer.complete_state = CompletionState(
        Document(text, len(text)),
        [Completion(value, start_position=-0) for value in values],
        complete_index=None,
    )
    return buffer


def chat_api(handler) -> ChatApi:
    return ChatApi(
        CliConfig(host="http://test", api_key="hs_test"),
        transport=httpx.MockTransport(handler),
    )


# ---------------------------------------------------------------------------
# Candidate lists from the wire
# ---------------------------------------------------------------------------


def test_agent_picker_reads_active_definitions() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": "a1", "name": "code", "status": "active"},
                    {"id": "a2", "name": "reviewer", "status": "active"},
                    # A duplicate name must not appear twice in the menu.
                    {"id": "a3", "name": "code", "status": "active"},
                ]
            },
        )

    api = chat_api(handler)
    pairs = _pick_candidates(api, "agents", config=CliConfig(host="http://test"))

    assert seen["path"] == "/api/definitions/agents"
    assert seen["params"]["status"] == "active"
    assert pairs == [("code", "code"), ("reviewer", "reviewer")]


def test_model_picker_reads_the_chat_model_list_with_its_label() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(
            200,
            json={
                "default": "m1",
                "models": [
                    {"id": "m1", "name": "Model One"},
                    {"id": "m2", "name": "m2"},
                ],
            },
        )

    api = chat_api(handler)
    pairs = _pick_candidates(api, "models", config=CliConfig(host="http://test"))

    assert seen["path"] == "/api/chat/models"
    assert pairs == [("m1", "m1  Model One"), ("m2", "m2")]


def test_model_picker_falls_back_to_the_configured_default_only() -> None:
    """No model-validation endpoint exists for a CLI key; never invent an id."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    api = chat_api(handler)
    config = CliConfig(host="http://test", default_model="known-model")
    assert _pick_candidates(api, "models", config=config) == [
        ("known-model", "known-model")
    ]

    # Without a configured default there is nothing honest to offer: the
    # failure surfaces so the REPL can print it.
    api = chat_api(handler)
    with pytest.raises(Exception):
        _pick_candidates(api, "models", config=CliConfig(host="http://test"))


def test_session_picker_labels_rows_with_short_id_and_title() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat/sessions"
        assert request.url.params["kind"] == "chat"
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": "0123456789abcdef", "title": "Yesterday's thread"},
                    {"id": "fedcba9876543210", "title": None},
                ]
            },
        )

    api = chat_api(handler)
    pairs = _pick_candidates(api, "sessions", config=CliConfig(host="http://test"))

    assert pairs == [
        ("0123456789abcdef", "01234567  Yesterday's thread"),
        ("fedcba9876543210", "fedcba98"),
    ]


# ---------------------------------------------------------------------------
# Menu entries
# ---------------------------------------------------------------------------


def complete(text: str, **candidates: Any) -> list[Completion]:
    completer = SlashCommandCompleter(**candidates)
    return list(completer.get_completions(Document(text, len(text)), CompleteEvent()))


def test_candidate_label_is_display_only_and_the_value_is_inserted() -> None:
    [completion] = complete(
        "/session ",
        sessions=[Candidate(value="0123456789abcdef", label="01234567  Title")],
    )

    assert completion.text == "0123456789abcdef"
    assert "".join(fragment for _, fragment in completion.display) == (
        "01234567  Title"
    )


def test_set_candidates_replaces_the_menu_after_a_fetch() -> None:
    completer = SlashCommandCompleter()
    completer.set_candidates("agent", ["code", "reviewer"])

    texts = [
        completion.text
        for completion in completer.get_completions(Document("/agent ", 7), None)
    ]
    assert texts == ["code", "reviewer"]


def test_picker_enter_selects_the_first_entry_and_submits() -> None:
    buffer = menu_buffer("/agent ", ["code", "reviewer"])
    submitted: list[str] = []
    buffer.validate_and_handle = lambda: submitted.append(buffer.text)  # type: ignore[method-assign]

    handler_for(ENTER)(FakeEvent(buffer, FakeApp()))

    assert buffer.text == "/agent code"
    assert submitted == ["/agent code"]


def test_picker_escape_cancels_with_an_empty_result() -> None:
    buffer = menu_buffer("/agent ", ["code"])
    app = FakeApp()

    handler_for("escape")(FakeEvent(buffer, app))

    assert app.exit_result == ""
    assert buffer.complete_state is None


# ---------------------------------------------------------------------------
# Discoverability
# ---------------------------------------------------------------------------


def test_help_lists_every_command_with_arguments_and_the_picker_hint() -> None:
    text = repl_help_text()

    # Every row of the dispatcher's table is covered, with its call form and
    # its one-liner — not a hardcoded list that could drift from the table.
    for command in COMMAND_TABLE:
        assert command.usage in text
        assert command.summary in text
    assert "/model [name]" in text
    assert "/agent [name]" in text
    assert "/session [id|new]" in text
    assert "picker" in text
    assert "Tab completes" in text


def test_toolbar_and_banner_mention_slash_commands_and_completion() -> None:
    assert "/help" in HINT
    assert "/help" in toolbar_text(Status())
    assert "Tab completes" in BANNER_AFFORDANCE


# ---------------------------------------------------------------------------
# A real terminal
# ---------------------------------------------------------------------------

PTY_PICK_SCRIPT = """
import sys
from pathlib import Path

from lucent.cli.render import Renderer
from lucent.cli.repl import Repl


class Api:
    def submit_turn(self, **kwargs):
        return iter([])

    def resume_turn(self, **kwargs):
        return iter([])

    def cancel_turn(self, turn_id):
        pass

    def create_session(self, **kwargs):
        return {"id": "sess-1"}

    def get_turn(self, session_id):
        return None

    def list_sessions(self, **kwargs):
        return {"items": []}


def load(kind):
    if kind == "agents":
        return [("code", "code"), ("reviewer", "reviewer")]
    return []


renderer = Renderer(sys.stdout, color=True, width=80, interactive=True)
repl = Repl(
    api=Api(),
    session_id="sess-1",
    renderer=renderer,
    out=sys.stdout,
    err=sys.stderr,
    interactive=True,
    enable_history=False,
    candidate_loader=load,
)
repl.run()
Path(sys.argv[1]).write_text(str(repl.agent), encoding="utf-8")
"""

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")


def _strip_ansi(data: bytes) -> str:
    return ANSI_RE.sub("", data.decode("utf-8", "replace"))


def _drain(master: int, process: subprocess.Popen, seconds: float) -> bytes:
    deadline = time.monotonic() + seconds
    chunks: list[bytes] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select([master], [], [], min(0.05, remaining))
        if not ready:
            if process.poll() is not None:
                break
            continue
        try:
            chunk = os.read(master, 65536)
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
        if b"\x1b[6n" in chunk:
            os.write(master, b"\x1b[1;1R")
    return b"".join(chunks)


def _drain_until(
    master: int, process: subprocess.Popen, needle: str, seconds: float
) -> bytes:
    """Drain until *needle* has been painted, or the deadline passes."""
    deadline = time.monotonic() + seconds
    chunks: list[bytes] = []
    while time.monotonic() < deadline:
        chunk = _drain(master, process, min(0.1, deadline - time.monotonic()))
        if chunk:
            chunks.append(chunk)
            if needle in _strip_ansi(b"".join(chunks)):
                break
        elif process.poll() is not None:
            break
    return b"".join(chunks)


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(TERM="xterm-256color", LINES="24", COLUMNS="80")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    return env


def test_bare_agent_opens_a_menu_and_arrow_enter_selects_in_a_real_terminal(
    tmp_path,
) -> None:
    answer = tmp_path / "agent.txt"
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    process = subprocess.Popen(
        [sys.executable, "-c", PTY_PICK_SCRIPT, str(answer)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=str(REPO_ROOT),
        env=_env(),
        close_fds=True,
    )
    os.close(slave)
    transcript = b""
    try:
        # Let the prompt (and its toolbar) come up.
        transcript += _drain(master, process, 1.5)
        # A bare /agent with Enter, then wait for the menu to paint the names
        # that were never typed.
        os.write(master, b"/agent\r")
        transcript += _drain_until(master, process, "reviewer", 8.0)
        # Arrow-down highlights the first entry; Enter selects it.
        os.write(master, b"\x1b[B")
        transcript += _drain(master, process, 0.5)
        os.write(master, b"\r")
        transcript += _drain(master, process, 1.5)
        os.write(master, b"/quit\r")
        transcript += _drain(master, process, 8.0)
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)

    screen = _strip_ansi(transcript)
    # The menu listed the live names, neither of which was typed.
    assert "code" in screen
    assert "reviewer" in screen
    # The selection is reported and the toolbar repaints with the new agent.
    assert "agent -> code" in screen
    assert "agent code" in screen
    assert process.returncode == 0
    assert answer.read_text(encoding="utf-8") == "code"


# ---------------------------------------------------------------------------
# A non-TTY --json run
# ---------------------------------------------------------------------------

JSON_SCRIPT = """
import sys

from lucent.cli.render import Renderer
from lucent.cli.repl import Repl


class Api:
    def submit_turn(self, **kwargs):
        yield {"type": "session", "session_id": "sess-1", "turn_id": "t1"}, None
        yield {"type": "text_delta", "text": "hello"}, 1
        yield {"type": "message", "text": "hello"}, None
        yield {"type": "turn_finished", "turn_id": "t1", "status": "completed"}, None
        yield {"type": "done"}, None

    def resume_turn(self, **kwargs):
        return iter([])

    def cancel_turn(self, turn_id):
        pass


renderer = Renderer(sys.stdout, color=True, width=80, interactive=True)
repl = Repl(
    api=Api(),
    session_id="sess-1",
    renderer=renderer,
    out=sys.stdout,
    err=sys.stderr,
    json_mode=True,
    interactive=False,
    enable_history=False,
)
raise SystemExit(repl.run())
"""


def test_json_output_is_one_object_per_event_and_has_no_ansi_bytes() -> None:
    result = subprocess.run(
        [sys.executable, "-c", JSON_SCRIPT],
        input=b"hello\n/quit\n",
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=_env(),
        timeout=120,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    text = result.stdout.decode("utf-8")
    # A pipe is not a terminal: no prompt, no banner, no escapes.
    assert "\x1b" not in text
    assert "lucent>" not in text
    lines = text.splitlines()
    assert lines
    events = [json.loads(line) for line in lines]
    assert all("seq" in event and "type" in event for event in events)
    types = [event["type"] for event in events]
    assert "session" in types
    assert "text_delta" in types
    assert types[-1] == "done"
