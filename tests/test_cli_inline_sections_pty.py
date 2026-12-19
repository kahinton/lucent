"""End-to-end pty tests for the inline section switcher.

The unit tests prove the decisions. These tests prove the terminal contract
the feature exists for:

* everything printed before a section was opened is still in the captured
  stream after it closes — nothing was erased from scrollback;
* the switcher never enters the alternate screen (``ESC[?1049h`` is absent),
  which is what makes the transcript additive rather than replaceable;
* a key the section owns (``q`` while the Memories query line is capturing)
  is handled by the pane instead of quitting the view.

A raw pty never answers prompt_toolkit's cursor-position query, so
:class:`PtySession` answers it, exactly as the browser container's pty tests
do.
"""

from __future__ import annotations

import fcntl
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
from typing import Callable

import pytest

from tests.test_cli_browse_polish_pty import Screen

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(os.name != "posix", reason="pseudo terminals are a POSIX facility")

CSI_RE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
OSC_RE = re.compile(rb"\x1b\][^\x07]*(?:\x07|\x1b\\)")
TWO_BYTE_RE = re.compile(rb"\x1b[@-Z\\-_]")

#: Entering the alternate screen. Its absence is the feature.
ALT_SCREEN_ON = b"\x1b[?1049h"


def strip_ansi(data: bytes) -> bytes:
    data = CSI_RE.sub(b"", data)
    data = OSC_RE.sub(b"", data)
    return TWO_BYTE_RE.sub(b"", data)


def plain(data: bytes) -> str:
    return strip_ansi(data).decode("utf-8", "replace")


class PtySession:
    """A child process on a real pty, with the cursor-position reply wired."""

    def __init__(self, argv: list[str], *, rows: int = 32, columns: int = 110) -> None:
        self.master, slave = pty.openpty()
        fcntl.ioctl(
            slave,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", rows, columns, 0, 0),
        )
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
            env=_child_env(),
            cwd=str(REPO_ROOT),
            start_new_session=True,
        )
        os.close(slave)
        self.data = b""
        self._scan = b""

    def _read(self, timeout: float) -> bytes:
        ready, _, _ = select.select([self.master], [], [], timeout)
        if not ready:
            return b""
        try:
            chunk = os.read(self.master, 65536)
        except OSError:
            return b""
        if chunk:
            self.data += chunk
            self._scan = (self._scan + chunk)[-64:]
            if b"\x1b[6n" in self._scan:
                self._scan = b""
                try:
                    os.write(self.master, b"\x1b[1;1R")
                except OSError:
                    pass
        return chunk

    def wait_until(self, predicate: Callable[[bytes], bool], timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._read(0.1)
            if predicate(self.data):
                return True
            if self.proc.poll() is not None:
                while self._read(0.05):
                    pass
                return predicate(self.data)
        return predicate(self.data)

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def finish(self, timeout: float = 15.0) -> int:
        deadline = time.monotonic() + timeout
        idle = 0
        while time.monotonic() < deadline:
            if self._read(0.02):
                idle = 0
                continue
            idle += 1
            if self.proc.poll() is not None and idle >= 5:
                break
        return self.proc.wait(timeout=5)

    def close(self) -> None:
        try:
            os.close(self.master)
        except OSError:
            pass
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)


def _child_env() -> dict[str, str]:
    home = REPO_ROOT / ".pytest_cache" / "inline-sections-home"
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "TERM": "xterm-256color",
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "NO_COLOR": "",
        }
    )
    return env


#: A REPL with injected panes, so the section bodies are deterministic and no
#: request leaves the process. The fake turn API never streams.
REPL_SCRIPT = """
import sys

from lucent.cli.render import BannerInfo, Renderer
from lucent.cli.repl import Repl


class Api:
    def submit_turn(self, **kwargs):
        return iter(())

    def cancel_turn(self, turn_id):
        pass


class Pane:
    def __init__(self, title, body):
        self.key = title.lower()
        self.title = title
        self.refresh_seconds = None
        self.body = list(body)

    def load(self):
        pass

    def render(self, width):
        return list(self.body)

    def status(self):
        return self.title.lower() + " ready"


class TypingPane(Pane):
    capturing = False

    def __init__(self, title, body):
        super().__init__(title, body)
        self.status_text = "memories ready"

    def status(self):
        return self.status_text

    def handle_key(self, key):
        if key == "/":
            self.capturing = True
            self.status_text = "INSERT capture"
            self.body = ["MEMORY-QUERY-CAPTURE-MARKER"]
            return True
        if key == "q" and self.capturing:
            # The pane owns q: it records the character and changes its own
            # footer, which the container then repaints.
            self.status_text = "TYPED-Q-MARKER"
            self.body = ["TYPED-Q-MARKER"]
            return True
        if key == "escape" and self.capturing:
            self.capturing = False
            self.status_text = "BLURRED-MARKER"
            self.body = ["MEMORY-NAVIGATE-MARKER"]
            return True
        return False


typing = TypingPane("Memories", ["MEMORY-LIST-MARKER"])


def panes():
    return [
        Pane("Activity", ["ACTIVITY-BODY-MARKER"]),
        Pane("Requests", ["REQUESTS-BODY-MARKER"]),
        typing,
        Pane("Handoffs", ["HANDOFFS-BODY-MARKER"]),
        Pane("Definitions", ["DEFINITIONS-BODY-MARKER"]),
    ]


print("PRIOR-TRANSCRIPT-MARKER", flush=True)
renderer = Renderer(sys.stdout)
repl = Repl(
    api=Api(),
    session_id="aaaaaaaa-1111-2222-3333-444444444444",
    renderer=renderer,
    out=sys.stdout,
    err=sys.stderr,
    interactive=True,
    enable_history=False,
    banner=BannerInfo(
        version="test",
        host="http://127.0.0.1:8766",
        agent="lucent-dev",
        model="banner-model-marker",
        session_id="aaaaaaaa-1111-2222-3333-444444444444",
    ),
    section_loader=panes,
)
raise SystemExit(repl.run())
"""


def _prompt_returned_after(data: bytes, marker: bytes) -> bool:
    """Whether an ordinary prompt was painted after *marker*."""
    text = plain(data)
    return text.rfind("lucent>") > text.rfind(marker.decode())


#: The pty every screen assertion is replayed against.
ROWS, COLUMNS = 32, 110


def _screen(session: PtySession) -> Screen:
    screen = Screen(rows=ROWS, columns=COLUMNS)
    screen.feed(session.data)
    return screen


def wait_for_screen(session: PtySession, needle: str, timeout: float = 15.0) -> bool:
    """Whether *needle* is visible on a replayed screen.

    prompt_toolkit repaints by diff, so the byte stream is not a transcript:
    the body line of a changed frame can be split by cursor moves. The screen
    is what the user actually sees.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session._read(0.1)  # noqa: SLF001 — the harness's own reader
        if needle in _screen(session).text():
            return True
        if session.proc.poll() is not None:
            break
    return needle in _screen(session).text()


def test_opening_and_closing_a_section_keeps_the_transcript(tmp_path: Path) -> None:
    session = PtySession([sys.executable, "-c", REPL_SCRIPT])
    try:
        assert session.wait_until(lambda data: b"lucent>" in data), plain(session.data)[-2000:]
        assert b"banner-model-marker" in session.data
        assert b"PRIOR-TRANSCRIPT-MARKER" in session.data

        # Ctrl-S: one keystroke from the prompt.
        session.send(b"\x13")
        assert session.wait_until(
            lambda data: b"Sections" in data
            and all(
                title in data
                for title in (b"Activity", b"Requests", b"Memories", b"Handoffs", b"Definitions")
            )
        ), plain(session.data)[-2000:]

        # Enter picks the first section and draws it in place.
        session.send(b"\r")
        assert session.wait_until(lambda data: b"ACTIVITY-BODY-MARKER" in data), plain(
            session.data
        )[-2000:]

        # q (not capturing) closes it and the prompt returns below the section.
        session.send(b"q")
        assert session.wait_until(
            lambda data: _prompt_returned_after(data, b"ACTIVITY-BODY-MARKER")
        ), plain(session.data)[-2000:]

        session.send(b"/quit\r")
        assert session.finish() == 0

        # Additive, not a replacement: earlier output and the section itself
        # are both still in the stream after the view closed.
        assert b"PRIOR-TRANSCRIPT-MARKER" in session.data
        assert b"ACTIVITY-BODY-MARKER" in session.data
        # Never the alternate screen: the feature's core constraint.
        assert ALT_SCREEN_ON not in session.data
        assert b"\x1b[?1049l" not in session.data
    finally:
        session.close()


def test_alt_digit_jumps_straight_to_its_section(tmp_path: Path) -> None:
    """``ESC 2`` — Option-2 — opens Requests without the chooser.

    This is the wire form: a terminal sends Alt-2 as an escape byte followed
    by ``2``, so the test sends those two bytes, not a prompt_toolkit key
    name. If this passes, the chord works in a real terminal that has Option
    as Meta.
    """
    session = PtySession([sys.executable, "-c", REPL_SCRIPT])
    try:
        assert session.wait_until(lambda data: b"lucent>" in data), plain(session.data)[-2000:]

        session.send(b"\x1b2")
        assert session.wait_until(lambda data: b"REQUESTS-BODY-MARKER" in data), plain(
            session.data
        )[-2000:]
        # The chooser never painted: the shortcut is a jump, not a faster pick.
        assert b"up/down choose" not in session.data

        session.send(b"q")
        assert session.wait_until(
            lambda data: _prompt_returned_after(data, b"REQUESTS-BODY-MARKER")
        ), plain(session.data)[-2000:]

        session.send(b"/quit\r")
        assert session.finish() == 0

        # Scrollback survived the jump and the section frame is still there.
        assert b"PRIOR-TRANSCRIPT-MARKER" in session.data
        assert b"REQUESTS-BODY-MARKER" in session.data
        assert ALT_SCREEN_ON not in session.data
    finally:
        session.close()


def test_alt_digit_works_mid_draft_and_the_chooser_labels_the_shortcuts(
    tmp_path: Path,
) -> None:
    session = PtySession([sys.executable, "-c", REPL_SCRIPT])
    try:
        assert session.wait_until(lambda data: b"lucent>" in data), plain(session.data)[-2000:]

        # A half-typed message does not swallow the chord: it is a modifier
        # chord, so it can never be part of the text.
        session.send(b"a draft message")
        session.send(b"\x1b4")  # Handoffs
        assert session.wait_until(lambda data: b"HANDOFFS-BODY-MARKER" in data), plain(
            session.data
        )[-2000:]

        session.send(b"q")
        assert session.wait_until(
            lambda data: _prompt_returned_after(data, b"HANDOFFS-BODY-MARKER")
        ), plain(session.data)[-2000:]

        # The chooser teaches its own mapping: every row names its shortcut.
        session.send(b"\x13")
        assert session.wait_until(lambda data: b"up/down choose" in data), plain(session.data)[
            -2000:
        ]
        screen = _screen(session).text()
        assert "Sections" in screen
        for label in ("⌥1", "⌥2", "⌥3", "⌥4", "⌥5"):
            assert label in screen, (label, screen[-1500:])

        session.send(b"\x1b")
        session.send(b"/quit\r")
        assert session.finish() == 0

        assert ALT_SCREEN_ON not in session.data
    finally:
        session.close()


def test_a_section_key_is_handled_instead_of_quitting(tmp_path: Path) -> None:
    session = PtySession([sys.executable, "-c", REPL_SCRIPT])
    try:
        assert session.wait_until(lambda data: b"lucent>" in data), plain(session.data)[-2000:]

        # Ctrl-S, move to Memories (chooser j), open it.
        session.send(b"\x13")
        assert session.wait_until(lambda data: b"Sections" in data), plain(session.data)[-2000:]
        session.send(b"jj\r")
        assert session.wait_until(lambda data: b"MEMORY-LIST-MARKER" in data), plain(
            session.data
        )[-2000:]

        # "/" puts the pane in capture mode; the chrome says INSERT.
        session.send(b"/")
        assert wait_for_screen(session, "INSERT"), _screen(session).text()[-2000:]

        # q is the pane's character, not the container's quit: the pane's own
        # body and footer change, which only happens if it consumed the key.
        session.send(b"q")
        assert wait_for_screen(session, "TYPED-Q-MARKER"), _screen(session).text()[-2000:]

        # Escape only blurs the query; a second q now means close.
        session.send(b"\x1b")
        assert wait_for_screen(session, "BLURRED-MARKER"), _screen(session).text()[-2000:]
        session.send(b"q")
        assert session.wait_until(
            lambda data: _prompt_returned_after(data, b"BLURRED-MARKER")
        ), plain(session.data)[-2000:]

        session.send(b"/quit\r")
        assert session.finish() == 0

        assert b"PRIOR-TRANSCRIPT-MARKER" in session.data
        assert ALT_SCREEN_ON not in session.data
    finally:
        session.close()
