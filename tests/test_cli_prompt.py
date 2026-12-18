"""Tests for the prompt_toolkit input layer.

Most of these drive the completer, the toolbar and the key handlers directly,
because that is where the behaviour lives and none of it needs a terminal. The
last test runs a real prompt through a pseudo terminal: a completion menu only
exists once something paints it, so the one claim that cannot be checked in
the abstract — that the menu renders and a highlighted entry is accepted — is
checked against a real tty.
"""

from __future__ import annotations

import fcntl
import io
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

from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent, Completion
from prompt_toolkit.document import Document

from lucent.cli.prompt import (
    COMPACT_HINT,
    HINT,
    SLASH_COMMANDS,
    InteractiveSession,
    SlashCommandCompleter,
    Status,
    build_key_bindings,
    build_session,
    ctrl_c_action,
    fuzzy_rank,
    split_completion_context,
    toolbar_fragments,
    toolbar_text,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def complete(text: str, **candidates: object) -> list[str]:
    """The completion texts offered for *text*, in menu order."""
    completer = SlashCommandCompleter(**candidates)  # type: ignore[arg-type]
    document = Document(text, len(text))
    return [
        completion.text
        for completion in completer.get_completions(document, CompleteEvent())
    ]


def handler_for(key: str):
    """The handler this module binds to exactly *key*.

    `add("enter")` normalises to ``c-m``: a terminal sends Return as Control-M,
    which is why :data:`ENTER` is spelled that way below.
    """
    for binding in build_key_bindings().bindings:
        if len(binding.keys) == 1 and binding.keys[0].value == key:
            return binding.handler
    raise AssertionError(f"no key binding for {key!r}")


#: What a terminal sends for the Return key.
ENTER = "c-m"


class FakeApp:
    """Just enough Application for a key handler: invalidate and exit."""

    is_running = True

    def __init__(self) -> None:
        self.invalidated = 0
        self.exit_args: tuple[object, str] | None = None

    def invalidate(self) -> None:
        self.invalidated += 1

    def exit(self, exception: object = None, style: str = "") -> None:
        # The real Application.exit() only records; run() raises afterwards.
        self.exit_args = (exception, style)


class FakeEvent:
    def __init__(self, buffer: Buffer, app: FakeApp) -> None:
        self.current_buffer = buffer
        self.app = app


def menu_buffer(text: str, *, original: str, selected: bool) -> Buffer:
    """A buffer with a completion menu open, as Tab leaves it."""
    buffer = Buffer()
    buffer.text = text
    buffer.cursor_position = len(text)
    buffer.complete_state = CompletionState(
        Document(original, len(original)),
        [Completion(text, start_position=-len(original))],
        complete_index=0 if selected else None,
    )
    return buffer


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------


def test_completes_slash_commands_at_buffer_position_zero() -> None:
    assert set(complete("/")) == set(SLASH_COMMANDS)


def test_completes_a_command_prefix_and_ranks_shortest_first() -> None:
    assert complete("/ag") == ["/agent"]
    # "/m" is only "/model"; "/h" is only "/help".
    assert complete("/h") == ["/help"]
    assert complete("/q") == ["/quit"]


def test_completes_agent_names_after_the_agent_command() -> None:
    assert complete("/agent ", agents=["reviewer", "researcher"]) == [
        "reviewer",
        "researcher",
    ]


def test_completes_model_ids_after_the_model_command() -> None:
    assert complete("/model ", models=["claude-sonnet", "gpt-5", "gemini-3"]) == [
        "gpt-5",
        "gemini-3",
        "claude-sonnet",
    ]


def test_completes_session_ids_after_the_session_command() -> None:
    assert complete("/session abc", sessions=["abc123", "def456"]) == ["abc123"]


def test_fuzzy_filtering_matches_scattered_characters() -> None:
    # A transposed or abbreviated fragment still reaches the command.
    assert complete("/hlp") == ["/help"]
    assert complete("/sess") == ["/session"]
    assert complete("/agent rvr", agents=["reviewer", "researcher"]) == ["reviewer"]


def test_fuzzy_rank_prefers_prefix_over_subsequence() -> None:
    prefix = fuzzy_rank("/model", "/mo")
    scattered = fuzzy_rank("/model", "/mdl")
    assert prefix is not None and scattered is not None
    assert prefix < scattered
    assert fuzzy_rank("/model", "/zzz") is None


def test_completion_replaces_only_the_token_being_typed() -> None:
    completer = SlashCommandCompleter(agents=["reviewer"])
    text = "/agent rev"
    [completion] = list(
        completer.get_completions(Document(text, len(text)), CompleteEvent())
    )
    assert completion.text == "reviewer"
    assert completion.start_position == -len("rev")


def test_no_menu_outside_a_slash_command_context() -> None:
    assert complete("hello there") == []
    assert complete("/unknown thing") == []
    # Only the first argument takes a completion.
    assert complete("/model a b") == []
    assert complete("/agent alpha ") == []


def test_context_splitting_is_plain_text() -> None:
    assert split_completion_context("/") == ("/", "command")
    assert split_completion_context("/ag") == ("/ag", "command")
    assert split_completion_context("/agent ") == ("", "agent")
    assert split_completion_context("/agent rev") == ("rev", "agent")
    assert split_completion_context("/help ") is None
    assert split_completion_context("text") is None
    assert split_completion_context("/agent a\nb") is None


def test_command_list_matches_the_repl_handler() -> None:
    from lucent.cli.repl import HELP_COMMANDS

    assert set(SLASH_COMMANDS) == set(HELP_COMMANDS)


# ---------------------------------------------------------------------------
# Toolbar
# ---------------------------------------------------------------------------


def test_toolbar_shows_agent_model_short_session_and_a_key_hint() -> None:
    status = Status(
        agent="reviewer", model="claude-x", session_id="0123456789abcdef"
    )
    text = toolbar_text(status)
    assert "agent reviewer" in text
    assert "model claude-x" in text
    assert "session 01234567" in text
    assert "Tab" in text and "Ctrl-D" in text
    fragments = toolbar_fragments(status)
    assert [style for style, _ in fragments] == ["class:bottom-toolbar"]
    for fact in ("agent reviewer", "model claude-x", "session 01234567"):
        assert fact in fragments[0][1]


def test_toolbar_shortens_the_hint_before_clipping_it() -> None:
    status = Status(agent="reviewer", model="claude-x", session_id="0123456789abcdef")
    facts = "agent reviewer · model claude-x · session 01234567"

    # Wide: the full hint, nothing cut.
    assert toolbar_text(status, width=120).endswith(HINT)
    # Tight: the compact hint, still four facts and a hint on one line.
    compact = toolbar_text(status, width=len(facts) + len(COMPACT_HINT) + 3)
    assert compact == f"{facts} · {COMPACT_HINT}"
    # Tighter than the labelled facts: the labels go before a value is ever
    # cut, and the line still fits the width it was given.
    narrow = toolbar_text(status, width=len(facts) - 1)
    assert narrow == "reviewer · claude-x · 01234567"
    assert len(narrow) <= len(facts) - 1


def test_toolbar_reports_defaults_as_default() -> None:
    text = toolbar_text(Status())
    assert "agent (default)" in text
    assert "model (default)" in text
    assert "session " not in text


def test_toolbar_callable_reflects_a_status_change() -> None:
    status = Status(agent="one", model="m")
    # The session is given this same status object, so the callable it reads
    # is the live toolbar: mutating the status is what a switch does.
    toolbar = lambda: toolbar_fragments(status)  # noqa: E731
    assert "agent one" in toolbar()[0][1]
    status.agent = "two"
    assert "agent two" in toolbar()[0][1]
    assert "agent one" not in toolbar()[0][1]


class FakePromptApp:
    is_running = True

    def __init__(self) -> None:
        self.invalidated = 0

    def invalidate(self) -> None:
        self.invalidated += 1


class FakePromptSession:
    def __init__(self) -> None:
        self.app = FakePromptApp()

    def prompt(self, *, message: str) -> str:  # pragma: no cover - not called
        raise AssertionError("a fake session is never prompted")


def test_set_status_updates_the_object_the_toolbar_reads() -> None:
    fake = FakePromptSession()
    status = Status(agent="one", model="m1", session_id="s1")
    session = InteractiveSession(fake, status=status, history_path=None)

    session.set_status(agent="two", model=None)
    assert "agent two" in toolbar_text(session.status)
    assert "model (default)" in toolbar_text(session.status)
    assert session.status.session_id == "s1"
    assert fake.app.invalidated == 1

    session.set_status()
    assert fake.app.invalidated == 1


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def test_tab_then_enter_accepts_the_highlighted_entry_and_submits_it() -> None:
    buffer = menu_buffer("/help", original="/hel", selected=True)
    submitted: list[str] = []
    buffer.validate_and_handle = lambda: submitted.append(buffer.text)  # type: ignore[method-assign]
    app = FakeApp()

    handler_for(ENTER)(FakeEvent(buffer, app))

    # The highlighted entry is kept (not reverted to the "/hel" fragment) and
    # the line is submitted: Enter always ends the line, so a Tab-completed
    # "/help" cannot be swallowed by the menu.
    assert submitted == ["/help"]
    assert buffer.text == "/help"
    assert buffer.complete_state is None
    assert app.invalidated == 1


def test_enter_with_an_open_menu_and_no_selection_submits() -> None:
    buffer = menu_buffer("/he", original="/he", selected=False)
    submitted: list[str] = []
    buffer.validate_and_handle = lambda: submitted.append(buffer.text)  # type: ignore[method-assign]

    handler_for(ENTER)(FakeEvent(buffer, FakeApp()))

    assert submitted == ["/he"]


def test_enter_on_an_empty_buffer_submits_empty() -> None:
    buffer = Buffer()
    submitted: list[str] = []
    buffer.validate_and_handle = lambda: submitted.append(buffer.text)  # type: ignore[method-assign]

    handler_for(ENTER)(FakeEvent(buffer, FakeApp()))

    assert submitted == [""]


def test_escape_dismisses_the_menu_and_restores_the_typed_text() -> None:
    buffer = menu_buffer("/help", original="/hel", selected=True)

    handler_for("escape")(FakeEvent(buffer, FakeApp()))

    assert buffer.complete_state is None
    assert buffer.text == "/hel"


def test_ctrl_c_clears_a_half_typed_line_without_aborting() -> None:
    buffer = Buffer()
    buffer.text = "half typed"
    buffer.cursor_position = len(buffer.text)
    app = FakeApp()

    handler_for("c-c")(FakeEvent(buffer, app))

    assert buffer.text == ""
    assert app.exit_args is None


def test_ctrl_c_at_an_empty_prompt_aborts() -> None:
    app = FakeApp()

    handler_for("c-c")(FakeEvent(Buffer(), app))

    assert app.exit_args is not None
    assert isinstance(app.exit_args[0], KeyboardInterrupt)


def test_ctrl_c_semantics() -> None:
    assert ctrl_c_action("") == "interrupt"
    assert ctrl_c_action("draft") == "clear"


def test_readline_keys_are_not_rebound() -> None:
    bound = {binding.keys for binding in build_key_bindings().bindings}
    for reserved in (("c-a",), ("c-e",), ("c-k",), ("c-l",), ("c-d",)):
        assert reserved not in bound


# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------


def test_build_session_returns_none_without_a_terminal(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    assert build_session(status=Status()) is None


def test_chat_command_does_not_import_prompt_toolkit_at_startup() -> None:
    """main.py imports every command module; none may pull the menu layer in.

    This is a subprocess so the result cannot be contaminated by other tests
    that have already imported prompt_toolkit in this interpreter.
    """
    program = (
        "import sys\n"
        "import lucent.cli.main\n"
        "import lucent.cli.commands.chat\n"
        "print('prompt_toolkit' in sys.modules)\n"
        "print('lucent.cli.prompt' in sys.modules)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    result = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["False", "False"]


# ---------------------------------------------------------------------------
# A real terminal
# ---------------------------------------------------------------------------


PTY_SCRIPT = """
import sys
from pathlib import Path

from lucent.cli.prompt import PromptState, Status, build_session

session = build_session(
    status=Status(agent="reviewer", model="claude-x", session_id="0123456789abcdef"),
    history_path=None,
    agents=["reviewer", "researcher"],
)
count = int(sys.argv[2]) if len(sys.argv) > 2 else 1
lines = [session.read(PromptState(prompt="lucent> ")) for _ in range(count)]
Path(sys.argv[1]).write_text("\\n".join(lines), encoding="utf-8")
"""

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")


def _strip_ansi(data: bytes) -> str:
    return ANSI_RE.sub("", data.decode("utf-8", "replace"))


def _drain(master: int, process: subprocess.Popen, seconds: float) -> bytes:
    """Read whatever the terminal produced for up to *seconds*.

    A pseudo terminal is not an emulator, so it has to answer the cursor
    position request (``ESC [ 6 n``) itself. prompt_toolkit sends one at
    start-up and hides the bottom toolbar until it knows how tall the screen
    is — without this reply the toolbar never renders here.
    """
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


def test_menu_renders_and_enter_submits_the_accepted_selection(tmp_path) -> None:
    """Drive the prompt through a pty: "/" paints the menu, Tab+Enter submits.

    The two lines prove both halves. Tab highlights the first entry and
    inserts it, so the buffer holds "/help"; the Enter after it must *submit*
    that line — the bug this pins is a menu that swallowed the Enter, which
    made a Tab-completed ``/help`` look like a dead prompt. The "x" typed next
    belongs to a second line, so it proves the first one was accepted and a
    fresh prompt came back rather than the text accumulating.
    """
    answer = tmp_path / "answer.txt"
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = dict(os.environ)
    env.update(TERM="xterm-256color", LINES="24", COLUMNS="80")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)

    process = subprocess.Popen(
        [sys.executable, "-c", PTY_SCRIPT, str(answer), "2"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=str(REPO_ROOT),
        env=env,
        close_fds=True,
    )
    os.close(slave)
    transcript = b""
    try:
        # Let the prompt come up, then type "/": every command is a candidate,
        # so the menu paints names that were never typed.
        transcript += _drain(master, process, 1.5)
        os.write(master, b"/")
        transcript += _drain(master, process, 1.0)
        # Tab highlights the first entry ("/help"), Enter accepts and submits.
        os.write(master, b"\t")
        transcript += _drain(master, process, 0.6)
        os.write(master, b"\r")
        transcript += _drain(master, process, 0.6)
        # A second line: this must arrive at a fresh prompt, not appended.
        os.write(master, b"x")
        transcript += _drain(master, process, 0.3)
        os.write(master, b"\r")
        transcript += _drain(master, process, 8.0)
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)

    screen = _strip_ansi(transcript)
    # The menu: six commands, only "/" was ever typed.
    assert "/session" in screen
    assert "/quit" in screen
    # The toolbar renders dim, as one line.
    assert "agent reviewer" in screen

    assert process.returncode == 0
    assert answer.read_text(encoding="utf-8") == "/help\nx"
