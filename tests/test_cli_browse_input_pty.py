"""Real-terminal proof that a pane can own the keyboard in ``browse``.

Unit tests fire the application's key handler directly. This file spawns the
real container on a pseudo terminal and types into the Memories pane one
character at a time, so what is proved is what a user actually gets: ``q``,
``j``, ``9`` and ``?`` become characters of the search query instead of the
global quit, scroll, pane jump and help bindings, and one Escape steps back
from a memory's detail view rather than closing the application.

Nine panes are installed on purpose: with fewer than nine, a leaked ``9``
would be an ignored out-of-range jump and prove nothing. Here pane nine has a
visible body marker, so a leak changes the screen.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from tests.test_cli_browse_pty import PtySession, child_env, plain, strip_ansi

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="pseudo terminals are a POSIX facility"
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: A container over the real Memories pane with an in-process client, plus
#: eight stub panes so a leaked digit is observable. No server, no API key.
MEMORY_BROWSE_SCRIPT = """
from lucent.cli.browse import run_browse
from lucent.cli.panes.memories import MemoriesPane

MEMORY = {
    "id": "m-1",
    "type": "experience",
    "importance": 5,
    "content": "the needle memory",
    "content_truncated": False,
    "tags": ["cli"],
    "username": "kyle",
    "created_at": "2026-12-15T10:00:00+00:00",
    "updated_at": "2026-12-15T11:00:00+00:00",
    "lifecycle_stage": None,
    "last_accessed_at": None,
    "access_count": 0,
    "related_memory_ids": [],
}


class Client:
    def get(self, path, params=None):
        if path.startswith("/api/memories/"):
            return dict(MEMORY, content="the needle memory body")
        return {
            "memories": [MEMORY],
            "total_count": 1,
            "offset": 0,
            "limit": 50,
            "has_more": False,
        }


class Other:
    refresh_seconds = None

    def __init__(self, number):
        self.number = number
        self.key = f"p{number}"
        self.title = f"P{number}"

    def load(self):
        pass

    def render(self, width):
        return [f"pane p{self.number} body marker"]

    def status(self):
        return f"p{self.number} ready"


panes = [MemoriesPane(client=Client())] + [Other(n) for n in range(2, 10)]
raise SystemExit(run_browse(panes=panes))
"""

#: What the list paints before any key is pressed.
LIST_MARKER = b"the needle memory"

#: The query text after "/qj9?" has been typed. The prompt's "/ " and the
#: typed text can land in different terminal writes, so the proof is the
#: typed text itself, which no global action would ever produce.
QUERY_TEXT = b"qj9?"


def test_query_owns_q_j_9_and_question_and_escape_steps_back(tmp_path: Path) -> None:
    session = PtySession([sys.executable, "-c", MEMORY_BROWSE_SCRIPT], env=child_env(tmp_path))
    try:
        assert session.wait_until(lambda data: LIST_MARKER in data), plain(session.data)[-2000:]

        # Type the query one character at a time, with four keys that are
        # global bindings in navigation mode (q quit, j scroll, 9 jump, ?
        # help). Every one must land in the query instead.
        for character in "/qj9?":
            session.send(character.encode())

        assert session.wait_until(lambda data: QUERY_TEXT in strip_ansi(data)), plain(
            session.data
        )[-2000:]
        typed = strip_ansi(session.data)

        assert session.proc.poll() is None, "q quit while it was a query character"
        assert b"  Keys" not in typed, "? opened the help overlay instead of typing"
        assert b"pane p9 body marker" not in typed, "9 jumped to the ninth pane"

        # Enter opens the selected memory; Escape must step back to the list
        # with the query intact, not end the app.
        session.send(b"\r")
        assert session.wait_until(lambda data: b"Escape back" in strip_ansi(data)), plain(
            session.data
        )[-2000:]
        assert b"the needle memory body" in strip_ansi(session.data)

        offset = len(strip_ansi(session.data))
        session.send(b"\x1b")
        assert session.wait_until(
            lambda data: QUERY_TEXT in strip_ansi(data)[offset:], timeout=10.0
        ), plain(session.data)[-2000:]
        assert session.proc.poll() is None, "Escape from the detail view killed the app"

        # Back in navigation mode a declined q still quits, exactly as before.
        session.send(b"q")
        assert session.finish() == 0
    finally:
        session.close()
