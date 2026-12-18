"""Layout acceptance tests for the CLI chrome.

The chrome is the prompt message, not a ``bottom_toolbar``: prompt_toolkit
paints a multi-line message on the rows directly above the input, so the two
rows hug the prompt by construction and the completion menu's float keeps the
whole input container to itself.

Three behaviours are pinned here, each at the terminal boundary:

* **Line two fits by dropping whole fields.** At 80, 60 and 40 columns no line
  exceeds the width, and no surviving segment is a truncated prefix of a real
  field — ``approval ask`` renders complete or not at all.
* **The first fetch fires at chrome start.** The refresher collects once
  before it ever waits, so ``state loading`` lasts one round trip rather than
  one interval. A recording clock stands in for the wake event, which makes
  the ordering deterministic.
* **The completion menu still paints.** The message approach must not clip
  the menu float: a real pty types ``/``, sees every command, and Tab+Enter
  submits the highlighted one.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from lucent.cli.prompt import (
    CHROME_REFRESH_SECONDS,
    ChromeCounts,
    ChromeRefresher,
    Status,
    toolbar_text,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


#: Every field line two may render, in both its labelled and compact forms.
#: A surviving segment must be one of these, whole: anything else is a slice.
WHOLE_FIELDS = frozenset(
    {
        "agent lucent-dev",
        "model deepseek-v4.1-flash:cloud",
        "session 01234567",
        "reasoning low",
        "approval ask",
        "lucent-dev",
        "deepseek-v4.1-flash:cloud",
        "01234567",
    }
)


@pytest.mark.parametrize("width", [80, 60, 40])
def test_line_two_drops_whole_fields_at_eighty_sixty_forty(width: int) -> None:
    status = Status(
        agent="lucent-dev",
        model="deepseek-v4.1-flash:cloud",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
    )

    line = toolbar_text(status, width=width)

    assert len(line) <= width
    for segment in line.split(" · ") if line else ():
        assert segment in WHOLE_FIELDS, f"{segment!r} is not a whole field"
        # A clipped field is a proper prefix of a real one; whole fields never
        # are. This is the "approval" (from "approval ask") defect in general.
        assert not any(
            field.startswith(segment) and field != segment for field in WHOLE_FIELDS
        ), f"{segment!r} is a truncated prefix"


def test_sixty_columns_renders_approval_whole_or_not_at_all() -> None:
    status = Status(
        agent="lucent-dev",
        model="deepseek-v4.1-flash:cloud",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
    )

    segments = toolbar_text(status, width=60).split(" · ")

    assert "approval ask" in segments or "approval" not in " ".join(segments)


def test_the_first_fetch_fires_before_the_first_wait() -> None:
    # The first fetch is at chrome start, not after the 15s interval: the
    # refresher collects once and only then waits. Substituting the wake
    # event for a recording clock makes the order deterministic.
    calls: list[ChromeCounts] = []

    def collect() -> ChromeCounts:
        calls.append(ChromeCounts(running=1))
        return calls[-1]

    refresher = ChromeRefresher(
        collect, lambda counts: None, seconds=CHROME_REFRESH_SECONDS
    )

    class _Clock:
        """The refresher's wake event, recording the order of operations."""

        def __init__(self) -> None:
            self.waits: list[float] = []
            self.calls_at_first_wait = -1

        def wait(self, seconds: float) -> bool:
            self.waits.append(seconds)
            if len(self.waits) == 1:
                self.calls_at_first_wait = len(calls)
                refresher.stop()
            return True

        def set(self) -> None:
            pass

        def clear(self) -> None:
            pass

    clock = _Clock()
    refresher._wake = clock  # type: ignore[assignment]
    refresher.start()
    try:
        refresher._thread.join(timeout=2.0)  # type: ignore[union-attr]
    finally:
        refresher.stop()

    assert clock.calls_at_first_wait == 1, "the fetch must precede the first wait"
    assert not clock.waits or clock.waits[0] == refresher.seconds


#: A real prompt with the chrome on, two lines so the menu and a fresh prompt
#: are both exercised. No server: the chrome collector is a plain lambda.
PTY_SCRIPT = """
import sys
from pathlib import Path

from lucent.cli.prompt import ChromeCounts, PromptState, Status, build_session


def collect():
    return ChromeCounts(running=1, needs=0, handoffs=1, proposals=0, schedules=2)


session = build_session(
    status=Status(
        agent="lucent-dev",
        model="deepseek-v4.1-flash:cloud",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
        state_line=True,
    ),
    history_path=None,
    agents=["lucent-dev", "reviewer"],
    chrome=collect,
)
try:
    lines = [session.read(PromptState(prompt="lucent> ")) for _ in range(2)]
finally:
    session.stop_chrome()
Path(sys.argv[1]).write_text("\\n".join(lines), encoding="utf-8")
"""


@pytest.mark.skipif(os.name != "posix", reason="pseudo terminals are a POSIX facility")
def test_the_completion_menu_still_paints_over_the_prompt_message(tmp_path) -> None:
    from tests.test_cli_browse_pty import PtySession

    answer = tmp_path / "answer.txt"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)

    pty = PtySession(
        [sys.executable, "-c", PTY_SCRIPT, str(answer)], rows=30, columns=100, env=env
    )
    try:
        assert pty.wait_until(lambda data: b"lucent" in data, timeout=10), pty.data
        # "/" opens the menu with every command, all of them painted.
        pty.send(b"/")
        assert pty.wait_until(lambda data: b"/help" in data, timeout=5), pty.data
        painted = pty.data
        for command in (b"/agent", b"/model", b"/reasoning", b"/approval"):
            assert command in painted, f"{command!r} missing from the painted menu"
        # Tab highlights the first entry and inserts it; Enter submits it.
        pty.send(b"\t")
        pty.send(b"\r")
        pty.wait_until(lambda data: data.count(b"lucent> ") >= 2, timeout=10)
        pty.send(b"x")
        pty.send(b"\r")
        pty.finish()
    finally:
        pty.close()

    assert answer.read_text(encoding="utf-8").splitlines() == ["/help", "x"]
