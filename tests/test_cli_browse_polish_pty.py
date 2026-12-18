"""Real-terminal proof for four ``lucent-cli browse`` polish fixes.

Unit tests drive :class:`~lucent.cli.browse.BrowseState` and the application's
one key handler directly. These defects were only visible in a painted frame,
so this file spawns the real container on a real pseudo terminal:

* the tab bar carried the scaffold ``Activity`` pane *and* the real one;
* the footer kept offering ``q quit`` while the Memories query line owned the
  keyboard, where ``q`` is a typed character;
* the footer still named the list level after the pane had moved into a
  detail view, until the user pressed ``r``.

Two properties of a pty shape the harness:

* a raw pty never answers the cursor-position request (``ESC[6n``), and
  prompt_toolkit hides its layout while it waits for one, so every session
  goes through :class:`tests.test_cli_browse_pty.PtySession`;
* after the first frame prompt_toolkit paints by *diff* — it writes only the
  characters that changed — so the byte stream is not a transcript.
  :class:`Screen` replays the control sequences it emits and keeps what a
  user would actually see.

The first test paints the *real registry*; the other two put a single pane
with an in-process client in front of the real container, so the assertion is
about the container's painting and not about a server being up.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

from tests.test_cli_browse_pty import PtySession, child_env, plain, strip_ansi

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="pseudo terminals are a POSIX facility"
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: The pty size every screen assertion is replayed against.
ROWS = 30
COLUMNS = 160

#: The tab bar for the real registry, in order, with no duplicate tab.
TABS = ["Activity", "Requests", "Memories", "Handoffs", "Definitions"]

#: Any escape sequence prompt_toolkit can write: CSI, OSC, or a two-byte code.
_TOKEN = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)
_CSI = re.compile(r"\x1b\[([0-9;?]*)([ -/]*)([@-~])")


class Screen:
    """A minimal terminal: what the user would see, not the byte stream."""

    def __init__(self, *, rows: int = ROWS, columns: int = COLUMNS) -> None:
        self.rows = rows
        self.columns = columns
        self.grid = [[" "] * columns for _ in range(rows)]
        self.row = 0
        self.col = 0

    @property
    def lines(self) -> list[str]:
        return ["".join(row).rstrip() for row in self.grid]

    def text(self) -> str:
        return "\n".join(self.lines)

    # -- writing -----------------------------------------------------------

    def feed(self, data: bytes | str) -> None:
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
        position = 0
        for match in _TOKEN.finditer(text):
            for character in text[position : match.start()]:
                self._put(character)
            self._control(match.group(0))
            position = match.end()
        for character in text[position:]:
            self._put(character)

    def _put(self, character: str) -> None:
        if character == "\r":
            self.col = 0
        elif character == "\n":
            self.row = min(self.rows - 1, self.row + 1)
        elif character == "\b":
            self.col = max(0, self.col - 1)
        elif character in ("\x07", "\x00"):
            pass
        else:
            if self.col >= self.columns:
                self.col = 0
                self.row = min(self.rows - 1, self.row + 1)
            self.grid[self.row][self.col] = character
            self.col += 1

    def _erase_line(self, mode: int) -> None:
        if mode == 2:
            self.grid[self.row] = [" "] * self.columns
        elif mode == 0:
            for column in range(self.col, self.columns):
                self.grid[self.row][column] = " "
        elif mode == 1:
            for column in range(0, min(self.col + 1, self.columns)):
                self.grid[self.row][column] = " "

    def _erase_display(self, mode: int) -> None:
        if mode == 2:
            self.grid = [[" "] * self.columns for _ in range(self.rows)]
        elif mode == 0:
            self._erase_line(0)
            for row in range(self.row + 1, self.rows):
                self.grid[row] = [" "] * self.columns
        elif mode == 1:
            self._erase_line(1)
            for row in range(0, self.row):
                self.grid[row] = [" "] * self.columns

    def _control(self, sequence: str) -> None:
        match = _CSI.fullmatch(sequence)
        if match is None:
            return
        params, _intermediate, final = match.groups()
        numbers = [int(part) for part in params.split(";") if part.isdigit()]
        first = numbers[0] if numbers else 1
        if final in ("H", "f"):
            self.row = max(0, min(self.rows - 1, first - 1))
            column = numbers[1] if len(numbers) > 1 else 1
            self.col = max(0, min(self.columns - 1, column - 1))
        elif final == "J":
            self._erase_display(numbers[0] if numbers else 0)
        elif final == "K":
            self._erase_line(numbers[0] if numbers else 0)
        elif final == "A":
            self.row = max(0, self.row - first)
        elif final == "B":
            self.row = min(self.rows - 1, self.row + first)
        elif final == "C":
            self.col = min(self.columns - 1, self.col + first)
        elif final == "D":
            self.col = max(0, self.col - first)
        elif final == "G":
            self.col = max(0, min(self.columns - 1, first - 1))
        elif final == "d":
            self.row = max(0, min(self.rows - 1, first - 1))
        # Every other final byte is styling or mode state: no screen effect.


def screen_of(session: PtySession) -> Screen:
    screen = Screen()
    screen.feed(session.data)
    return screen


def footer_line(session: PtySession) -> str:
    """The footer row: the last line that carries the update stamp."""
    for line in reversed(screen_of(session).lines):
        if "updated" in line:
            return line
    return ""


def settle(session: PtySession, seconds: float = 0.3) -> int:
    """Drain pending output and return the current stream length."""
    session.wait_until(lambda _data: False, timeout=seconds)
    return len(session.data)


def offline_env(tmp_path: Path) -> dict[str, str]:
    """A terminal environment whose panes cannot reach any server.

    The tab bar is drawn before a pane's data matters, and a refused
    connection is contained as a pane error line, so the frame is the same
    whether or not a Lucent instance is running on this machine.
    """
    env = child_env(tmp_path)
    env["LUCENT_CLI_HOST"] = "http://127.0.0.1:9"
    return env


#: The real registry and the real panes: exactly what ``lucent-cli browse``
#: builds, so the tab bar painted here is the user's tab bar.
REGISTRY_SCRIPT = """
from lucent.cli.browse import run_browse

raise SystemExit(run_browse())
"""

#: One Memories pane over an in-process client. The real pane, the real
#: container, no server.
MEMORIES_INSERT_SCRIPT = """
from lucent.cli.browse import run_browse
from lucent.cli.panes.memories import MemoriesPane

MEMORY = {
    "id": "m-1",
    "type": "experience",
    "importance": 5,
    "content": "the needle memory",
    "tags": ["cli"],
    "username": "kyle",
    "created_at": "2026-12-15T10:00:00+00:00",
    "updated_at": "2026-12-15T11:00:00+00:00",
}


class Client:
    def get(self, path, params=None):
        return {
            "memories": [MEMORY],
            "total_count": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }


raise SystemExit(run_browse(panes=[MemoriesPane(client=Client())]))
"""

#: One Requests pane over an in-process client: a one-request list and that
#: request's detail, so Enter is a real level change inside the pane.
REQUESTS_DETAIL_SCRIPT = """
from lucent.cli.browse import run_browse
from lucent.cli.panes.requests import RequestsPane

REQUEST = {
    "id": "r-1",
    "title": "the needle request",
    "status": "pending_approval",
    "created_at": "2026-12-15T10:00:00+00:00",
    "updated_at": "2026-12-15T10:00:00+00:00",
}
DETAIL = dict(REQUEST, description="a request body", task_tree=[])


class Client:
    def get(self, path, params=None):
        if path.endswith("/r-1"):
            return dict(DETAIL)
        return {
            "items": [dict(REQUEST)],
            "total_count": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }


raise SystemExit(run_browse(panes=[RequestsPane(client=Client())]))
"""


def test_the_first_frame_has_one_activity_tab_in_the_defined_order(
    tmp_path: Path,
) -> None:
    session = PtySession(
        [sys.executable, "-c", REGISTRY_SCRIPT],
        rows=ROWS,
        columns=COLUMNS,
        env=offline_env(tmp_path),
    )
    try:
        assert session.wait_until(
            lambda data: b"Definitions" in strip_ansi(data)
        ), plain(session.data)[-3000:]

        tab_bar = screen_of(session).lines[0]
        assert tab_bar.split() == TABS, tab_bar
        assert tab_bar.count("Activity") == 1, "the scaffold tab is back"
    finally:
        session.close()


def test_typing_a_query_switches_the_footer_to_insert_hints(tmp_path: Path) -> None:
    session = PtySession(
        [sys.executable, "-c", MEMORIES_INSERT_SCRIPT],
        rows=ROWS,
        columns=COLUMNS,
        env=child_env(tmp_path),
    )
    try:
        assert session.wait_until(
            lambda data: b"q quit" in strip_ansi(data)
        ), plain(session.data)[-3000:]
        assert "q quit" in footer_line(session), "the list footer offers q quit"

        mark = settle(session)
        session.send(b"/")
        for character in "needle":
            session.send(character.encode())

        assert session.wait_until(
            lambda data: b"INSERT" in strip_ansi(data[mark:])
        ), plain(session.data)[-3000:]
        settle(session)

        footer = footer_line(session)
        assert "INSERT — Esc to navigate" in footer, footer
        assert "q quit" not in footer, "q types into the query; the footer must not offer it"
        assert "/ needle" in screen_of(session).text(), "the typed query is on screen"
        assert session.proc.poll() is None, "q must not have quit the container"
    finally:
        session.close()


def test_entering_a_request_detail_updates_the_footer_without_refresh(
    tmp_path: Path,
) -> None:
    session = PtySession(
        [sys.executable, "-c", REQUESTS_DETAIL_SCRIPT],
        rows=ROWS,
        columns=COLUMNS,
        env=child_env(tmp_path),
    )
    try:
        assert session.wait_until(
            lambda data: b"filter all" in strip_ansi(data)
        ), plain(session.data)[-3000:]
        assert "filter all" in footer_line(session), "the list footer names the list level"

        mark = settle(session)
        session.send(b"\r")

        assert session.wait_until(
            lambda data: b"detail" in strip_ansi(data[mark:])
        ), plain(session.data)[-3000:]
        settle(session)

        footer = footer_line(session)
        assert "detail · 0 tasks" in footer, footer
        assert "filter all" not in footer, "the list-level footer survived the level change"
        assert session.proc.poll() is None
    finally:
        session.close()
