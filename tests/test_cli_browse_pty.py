"""End-to-end pty tests for ``lucent-cli browse``.

The unit tests drive the application through a pipe, which never exercises the
real terminal: the alternate screen, the restore sequences, or a pty that does
not speak back. These tests spawn the actual process on a real pseudo
terminal.

A raw pty never answers the cursor-position request (``ESC[6n``), and
prompt_toolkit hides its layout while waiting for one, so :class:`PtySession`
answers it — the reason this file exists rather than a pipe-based test.
"""

from __future__ import annotations

import fcntl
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
from typing import Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(os.name != "posix", reason="pseudo terminals are a POSIX facility")

#: Any CSI sequence: ESC [ parameters intermediates final byte.
CSI_RE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
OSC_RE = re.compile(rb"\x1b\][^\x07]*(?:\x07|\x1b\\)")
TWO_BYTE_RE = re.compile(rb"\x1b[@-Z\\-_]")

#: The alternate-screen exit prompt_toolkit writes when the app finishes.
ALT_SCREEN_OFF = b"\x1b[?1049l"


def strip_ansi(data: bytes) -> bytes:
    """Remove every escape sequence, leaving only what a user would read."""
    data = CSI_RE.sub(b"", data)
    data = OSC_RE.sub(b"", data)
    return TWO_BYTE_RE.sub(b"", data)


def plain(data: bytes) -> str:
    return strip_ansi(data).decode("utf-8", "replace")


class PtySession:
    """A child process on a real pty, with the cursor-position reply wired."""

    def __init__(
        self,
        argv: list[str],
        *,
        rows: int = 30,
        columns: int = 100,
        env: dict[str, str] | None = None,
    ) -> None:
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
            env=env,
            cwd=str(REPO_ROOT),
            start_new_session=True,
        )
        os.close(slave)
        self.data = b""
        #: How many ESC[6n requests this pty answered.
        self.cpr_answers = 0
        self._scan = b""

    # -- reading -----------------------------------------------------------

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
            self._answer_terminal_queries(chunk)
        return chunk

    def _answer_terminal_queries(self, chunk: bytes) -> None:
        """Reply to the cursor-position request a raw pty otherwise ignores."""
        self._scan = (self._scan + chunk)[-64:]
        if b"\x1b[6n" not in self._scan:
            return
        self.cpr_answers += 1
        self._scan = b""
        try:
            os.write(self.master, b"\x1b[1;1R")
        except OSError:
            pass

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

    # -- writing / finishing ----------------------------------------------

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def finish(self, timeout: float = 15.0) -> int:
        """Keep reading while the child exits, then return its code.

        Reading must continue *through* exit: on macOS a pty master that is
        not being drained when the slave closes can lose the final buffered
        bytes — including the very restore sequences these tests assert on.
        """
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


def cli_path() -> Path:
    """The console script installed beside the test interpreter."""
    script = Path(sys.executable).with_name("lucent-cli")
    if script.exists():
        return script
    return Path(sys.executable)


def child_env(tmp_path: Path) -> dict[str, str]:
    """A terminal environment that cannot read the developer's config."""
    home = tmp_path / "home"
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


#: A second pane for the Tab test. Supplied through ``-c`` so the pty drives
#: the real application rather than a test-only rendering path.
TWO_PANE_SCRIPT = """
from lucent.cli.browse import run_browse
from lucent.cli.panes import PlaceholderPane


class Second:
    key = "second"
    title = "Second"
    refresh_seconds = None

    def load(self):
        pass

    def render(self, width):
        return ["second pane body marker"]

    def status(self):
        return "second ready"


raise SystemExit(run_browse(panes=[PlaceholderPane(), Second()]))
"""

#: What the injected placeholder paints; the two-pane test uses it to know
#: the first frame landed. Tests that drive the real registry assert on the
#: real tab labels instead, because no scaffold pane is registered there.
PLACEHOLDER_BODY = b"browse container is running"

#: A REPL with a fake transport: enough to exercise ``/browse`` for real
#: without a server, a key, or a turn. The banner is what proves the screen
#: the container covered is still there afterwards.
REPL_SCRIPT = """
import sys

from lucent.cli.repl import Repl
from lucent.cli.render import BannerInfo, Renderer


class Api:
    def submit_turn(self, **kwargs):
        return iter(())

    def cancel_turn(self, turn_id):
        pass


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
)
raise SystemExit(repl.run())
"""


def test_repl_browse_opens_the_inline_switcher_and_returns_to_the_banner(tmp_path: Path) -> None:
    """``/browse`` from the REPL opens the switcher above the prompt.

    The prompt requests a cursor position (``ESC[6n``); a raw pty must answer
    it or prompt_toolkit hides the layout. That is why this drives the REPL
    through :class:`PtySession` rather than a pipe. The section switcher is
    inline: it never takes the alternate screen, so the banner stays in the
    stream and the prompt returns below the chooser.
    """
    session = PtySession([sys.executable, "-c", REPL_SCRIPT], env=child_env(tmp_path))
    try:
        assert session.wait_until(lambda data: b"lucent>" in data)
        assert b"banner-model-marker" in session.data
        assert session.cpr_answers >= 1, "the prompt's cursor query went unanswered"

        session.send(b"/browse\r")
        # The chooser names the real sections in place; the REPL's banner
        # carries none of these words, so only the switcher can satisfy this.
        assert session.wait_until(
            lambda data: b"Sections" in data
            and b"Activity" in data
            and b"Requests" in data
        ), plain(session.data)[-2000:]

        session.send(b"q")
        assert session.wait_until(lambda data: plain(data).count("lucent>") >= 2), plain(
            session.data
        )[-2000:]

        session.send(b"/quit\r")
        assert session.finish() == 0

        # Nothing was replaced: the banner printed before the switcher is
        # still in the captured stream, and the alternate screen was never
        # entered or left.
        assert b"banner-model-marker" in session.data
        assert b"\x1b[?1049h" not in session.data
        assert ALT_SCREEN_OFF not in session.data
        # The prompt came back below the chooser rather than the app exiting.
        assert strip_ansi(session.data).count(b"lucent>") >= 2
    finally:
        session.close()


def test_browse_paints_its_own_tab_bar_and_exits_cleanly(tmp_path: Path) -> None:
    session = PtySession([str(cli_path()), "browse"], env=child_env(tmp_path))
    try:
        # Two real tab labels plus the footer's update stamp: the bar and the
        # footer are painted, so the frame the assertions below read is whole.
        assert session.wait_until(
            lambda data: b"Activity" in data and b"Requests" in data and b"updated" in data
        ), plain(session.data)[-2000:]

        seen = plain(session.data)
        # The title is painted by the tab bar; nothing in this test typed it.
        assert "Activity" in seen
        # Footer facts and hints are on screen too.
        assert "updated" in seen
        assert "Tab 1-9" in seen
        assert "? q" in seen

        session.send(b"q")
        assert session.finish() == 0

        # Restore: alternate screen left, cursor shown, nothing painted after.
        assert ALT_SCREEN_OFF in session.data
        assert b"\x1b[?25h" in session.data[session.data.rfind(ALT_SCREEN_OFF) :]
        tail = session.data[session.data.rfind(ALT_SCREEN_OFF) + len(ALT_SCREEN_OFF) :]
        assert strip_ansi(tail) == b"", "the app painted after restoring the screen"
        assert not session.data.endswith(b"\x1b"), "a truncated escape was left behind"
    finally:
        session.close()


def test_tab_switches_panes_in_the_real_application(tmp_path: Path) -> None:
    session = PtySession([sys.executable, "-c", TWO_PANE_SCRIPT], env=child_env(tmp_path))
    try:
        assert session.wait_until(lambda data: PLACEHOLDER_BODY in data)
        before = plain(session.data)
        # Both titles are in the tab bar, but only the active body is drawn.
        assert "Activity" in before and "Second" in before
        assert "second pane body marker" not in before

        session.send(b"\t")
        assert session.wait_until(lambda data: b"second pane body marker" in data), plain(
            session.data
        )[-2000:]

        session.send(b"q")
        assert session.finish() == 0
        tail = session.data[session.data.rfind(ALT_SCREEN_OFF) + len(ALT_SCREEN_OFF) :]
        assert strip_ansi(tail) == b""
    finally:
        session.close()


def test_a_redirected_stdout_receives_no_bytes(tmp_path: Path) -> None:
    result = subprocess.run(
        [str(cli_path()), "browse"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=child_env(tmp_path),
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == b"", "a refused run must not write to stdout"
    assert b"interactive terminal" in result.stderr
    assert b"\x1b" not in result.stdout + result.stderr


def test_json_refusal_is_named_and_escape_free(tmp_path: Path) -> None:
    result = subprocess.run(
        [str(cli_path()), "browse", "--json"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=child_env(tmp_path),
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["command"] == "browse"
    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_a_terminal"
    assert "--json" in payload["error"]["message"]
    assert b"\x1b" not in result.stdout
