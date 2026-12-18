"""Tests for the CLI chrome: the two-line live status toolbar.

Three contracts are pinned here.

* **The first line is live and honest.** Its five counts come from the
  endpoints the browse panes already read, through the same helpers, and a
  count that is only a scan of queued rows says so instead of implying a
  total. A page of rows is never mistaken for a count.
* **A failure degrades one field.** One dead endpoint leaves ``?`` in its own
  field while every other number renders; the collector and the refresher
  contain the exception so the REPL never sees it.
* **The chrome is terminal-only.** Off a TTY and under ``--json`` no prompt
  session is built, no thread starts, and no escape byte is ever written.

The HTTP layer is mocked at the transport boundary, so the tests drive the
real :class:`ApiClient`, the real ``_gather_background`` and the real Activity
pane event fold.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
from typing import Any

import httpx
import pytest

from lucent.cli.client import ApiClient
from lucent.cli.commands import activity as activity_command
from lucent.cli.config import CliConfig
from lucent.cli.panes import activity as activity_pane
from lucent.cli.prompt import (
    CHROME_REFRESH_SECONDS,
    COMPACT_HINT,
    COUNT_NOT_EXPOSED,
    FIRST_PAINT_SECONDS,
    LOADING_LINE,
    MIN_CHROME_REFRESH_SECONDS,
    SECTION_HINT,
    UNAVAILABLE_LINE,
    ChromeCounts,
    ChromeRefresher,
    InteractiveSession,
    PromptState,
    Status,
    build_session,
    chrome_line1,
    chrome_lines,
    prompt_message,
    toolbar_fragments,
    toolbar_text,
)
from lucent.cli.render import Renderer
from lucent.cli.repl import Repl, _collect_chrome_counts

QUEUE = activity_command.QUEUE_PATH
READY = activity_command.QUEUE_PENDING_PATH
PROPOSALS = activity_command.PROPOSALS_PATH
SCHEDULER = activity_command.SCHEDULER_SUMMARY_PATH
HANDOFFS_ATTENTION = activity_command.HANDOFFS_COUNT_PATH
HANDOFFS = activity_pane.HANDOFFS_PATH
EVENTS = activity_pane.EVENTS_PATH


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


def _event(event_type: str, task_id: str) -> dict[str, Any]:
    return {
        "event_type": event_type,
        "task_id": task_id,
        "task_title": "Run the state line",
        "request_title": "CLI chrome",
        "created_at": "2026-12-17T20:00:00+00:00",
    }


def _payloads(*, queue_total: int = 2) -> dict[str, Any]:
    """One realistic response per endpoint the chrome reads.

    The handoff page carries two rows and ``total_count`` 161 on purpose: the
    authoritative backlog is the only number the toolbar may show.
    """
    return {
        SCHEDULER: {
            "total": 13,
            "active": 10,
            "paused": 3,
            "completed": 0,
            "due_now": 0,
        },
        QUEUE: {
            "items": [
                {
                    "id": "q1",
                    "request_id": "req-1",
                    "title": "Needs approval",
                    "request_title": "Approve me",
                    "request_approval_status": "pending_approval",
                },
                {
                    "id": "q2",
                    "request_id": "req-2",
                    "title": "Already approved",
                    "request_title": "Ready",
                    "request_approval_status": "approved",
                },
            ],
            "total_count": queue_total,
            "offset": 0,
            "limit": 100,
            "has_more": queue_total > 2,
        },
        READY: {"total_count": 0},
        PROPOSALS: {
            "total": 1,
            "agents": [],
            "skills": [{"id": "proposal-1"}],
            "hooks": [],
            "mcp_servers": [],
            "managed_tools": [],
        },
        HANDOFFS: {
            "items": [{"id": "h1"}, {"id": "h2"}],
            "total_count": 161,
            "offset": 0,
            "limit": 1,
            "has_more": True,
        },
        HANDOFFS_ATTENTION: {"count": 4},
        EVENTS: [_event("claimed", "task-running")],
    }


def _client(
    payloads: dict[str, Any],
    *,
    failures: frozenset[str] = frozenset(),
    recorder: list[str] | None = None,
) -> ApiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if recorder is not None:
            recorder.append(path)
        if path in failures:
            return httpx.Response(500, json={"error": f"boom at {path}"})
        if path not in payloads:
            return httpx.Response(404, json={"error": f"no fake for {path}"})
        return httpx.Response(200, json=payloads[path])

    return ApiClient(
        CliConfig(host="http://lucent.test", api_key="test-key"),
        transport=httpx.MockTransport(handler),
        retries=0,
    )


def _counts(**overrides: Any) -> ChromeCounts:
    data = {
        "running": 3,
        "needs": 4,
        "handoffs": 161,
        "proposals": 1,
        "schedules": 10,
    }
    data.update(overrides)
    return ChromeCounts(**data)


# ---------------------------------------------------------------------------
# Both lines, with counts
# ---------------------------------------------------------------------------


def test_both_lines_show_live_counts_and_the_turn_settings() -> None:
    counts = _collect_chrome_counts(_client(_payloads()))
    status = Status(
        agent="dev",
        model="m1",
        session_id="0123456789abcdef",
        reasoning="dense",
        approval="ask",
        state_line=True,
        counts=counts,
    )

    lines = chrome_lines(status, width=200)
    assert len(lines) == 2

    summary, settings = lines
    assert "1 running" in summary
    assert "1 need you" in summary
    assert "161 handoffs" in summary
    assert "1 proposal" in summary
    assert "10 schedules" in summary

    for fact in (
        "agent dev",
        "model m1",
        "session 01234567",
        "reasoning dense",
        "approval ask",
    ):
        assert fact in settings
    assert SECTION_HINT in settings
    # No emoji, no escape bytes: the toolbar is plain terminal text.
    assert "\x1b" not in summary
    assert "\x1b" not in settings


def test_the_two_lines_travel_as_one_toolbar_fragment() -> None:
    status = Status(state_line=True, counts=_counts(), session_id="s1")

    fragments = toolbar_fragments(status)
    assert [style for style, _ in fragments] == ["class:bottom-toolbar"]
    first, second = fragments[0][1].split("\n")
    assert "3 running" in first
    assert "agent (default)" in second
    assert "\x1b" not in fragments[0][1]


def test_a_plain_status_stays_a_single_line() -> None:
    # Callers that never asked for a server summary keep exactly the toolbar
    # they had: one line, no thread, no newline.
    assert "\n" not in toolbar_fragments(Status())[0][1]


# ---------------------------------------------------------------------------
# Honesty about the approval scan
# ---------------------------------------------------------------------------


def test_the_approval_count_keeps_the_panes_fallback_wording() -> None:
    counts = _collect_chrome_counts(_client(_payloads()))

    line = chrome_line1(counts, width=200)
    assert f"1 need you ({COUNT_NOT_EXPOSED})" in line
    assert counts.needs_note == COUNT_NOT_EXPOSED


def test_a_truncated_scan_is_marked_as_a_lower_bound() -> None:
    # 179 queued rows, two on the page: the approval count is a scan, so it is
    # a minimum and the compact form must keep the marker when the note drops.
    counts = _collect_chrome_counts(_client(_payloads(queue_total=179)))

    assert "needs" in counts.lower_bound
    assert "1+ need you" in chrome_line1(counts, width=200)

    # The note survives while the field it qualifies is shown; once even the
    # bare field and its marker are all that fit, the `+` still says "minimum".
    assert COUNT_NOT_EXPOSED in chrome_line1(counts, width=60)
    narrow = chrome_line1(counts, width=30)
    assert "1+ need you" in narrow
    assert COUNT_NOT_EXPOSED not in narrow


def test_the_handoff_count_is_the_total_not_the_page() -> None:
    counts = _collect_chrome_counts(_client(_payloads()))

    assert counts.handoffs == 161
    line = chrome_line1(counts, width=0)
    assert "161 handoffs" in line
    assert "2 handoffs" not in line


def test_plural_nouns_follow_the_count() -> None:
    line = chrome_line1(
        ChromeCounts(running=1, needs=1, handoffs=1, proposals=1, schedules=1),
        width=0,
    )
    assert "1 running" in line
    assert "1 handoff" in line
    assert "1 proposal" in line
    assert "1 schedule" in line


# ---------------------------------------------------------------------------
# Failure containment
# ---------------------------------------------------------------------------


def test_one_failing_endpoint_degrades_only_its_field() -> None:
    counts = _collect_chrome_counts(
        _client(_payloads(), failures=frozenset({PROPOSALS}))
    )

    line = chrome_line1(counts, width=200)
    assert "? proposal" in line
    assert "1 running" in line
    assert "1 need you" in line
    assert "161 handoffs" in line
    assert "10 schedules" in line


def test_a_failing_events_endpoint_degrades_running_alone() -> None:
    counts = _collect_chrome_counts(
        _client(_payloads(), failures=frozenset({EVENTS}))
    )

    line = chrome_line1(counts, width=200)
    assert "? running" in line
    assert "1 need you" in line
    assert "161 handoffs" in line


def test_the_first_snapshot_and_total_failure_are_stated_plainly() -> None:
    assert chrome_line1(None) == LOADING_LINE
    assert chrome_line1(ChromeCounts()) == UNAVAILABLE_LINE


def test_a_raising_collector_is_contained_by_the_refresher() -> None:
    published: list[ChromeCounts] = []

    def boom() -> ChromeCounts:
        raise RuntimeError("server unreachable")

    refresher = ChromeRefresher(boom, published.append, seconds=1)
    refresher.refresh_once()

    assert published == [ChromeCounts()]
    # The slow beat has a floor: this is a status line, not a poller.
    assert refresher.seconds == MIN_CHROME_REFRESH_SECONDS


def test_a_turn_requests_a_refresh_without_blocking() -> None:
    class RecordingSession:
        def __init__(self) -> None:
            self.refreshes = 0
            self.stops = 0

        def read(self, state: Any) -> str:  # pragma: no cover - not reached
            raise EOFError

        def set_status(self, **fields: Any) -> None:
            pass

        def save_history(self) -> None:
            pass

        def refresh_chrome(self) -> None:
            self.refreshes += 1

        def stop_chrome(self) -> None:
            self.stops += 1

    class StreamApi:
        def submit_turn(self, **kwargs: Any):
            return iter(
                [
                    ({"type": "session", "turn_id": "turn-1"}, None),
                    ({"type": "turn_finished", "status": "completed"}, None),
                    ({"type": "done"}, None),
                ]
            )

        def cancel_turn(self, turn_id: str) -> None:
            pass

    out = io.StringIO()
    session = RecordingSession()
    repl = Repl(
        api=StreamApi(),
        session_id="sess-1",
        renderer=Renderer(out, color=False, width=0, interactive=False),
        out=out,
        err=io.StringIO(),
        input_fn=lambda: (_ for _ in ()).throw(EOFError),
        interactive=False,
        enable_history=False,
    )
    repl._input_session = session
    # The prompt state class is normally installed by ``_build_prompt_session``;
    # a directly injected session needs it for the read call.
    repl._prompt_state_cls = PromptState

    assert repl.run_once("hello") == 0
    assert session.refreshes == 1

    # The loop's own exit path stops the background fetch.
    assert repl.run() == 0
    assert session.stops == 1


# ---------------------------------------------------------------------------
# Narrow terminals
# ---------------------------------------------------------------------------


def test_narrow_width_drops_whole_fields_in_a_stable_order() -> None:
    counts = _counts()
    full = chrome_line1(counts, width=0)
    parts = full.split(" · ")

    for width in (80, 60, 40):
        line = chrome_line1(counts, width=width)
        assert len(line) <= width
        kept = line.split(" · ")
        # Every surviving token is a whole field, in the full line's order.
        assert kept == [part for part in parts if part in kept]

    # The actionable field is the last to go.
    assert "need you" in chrome_line1(counts, width=12)
    # Nothing fits: the toolbar falls back to the turn settings alone.
    assert chrome_line1(counts, width=8) == ""


def test_narrow_width_degrades_the_state_line_before_the_turn_settings() -> None:
    status = Status(
        agent="dev",
        model="m1",
        session_id="0123456789abcdef",
        reasoning="dense",
        approval="ask",
        state_line=True,
        counts=_counts(),
    )

    wide = chrome_lines(status, width=200)
    assert len(wide) == 2

    narrow = chrome_lines(status, width=40)
    # Line 1 gives fields up; line 2 keeps the turn settings it can and drops
    # the identity labels rather than a turn setting.
    assert len(narrow[0]) <= 40
    assert "reasoning dense" in narrow[-1]
    assert "approval ask" in narrow[-1]
    assert "agent dev" not in narrow[-1]
    assert len(narrow[-1]) < len(wide[-1])


def test_a_hint_never_survives_a_width_that_cannot_hold_it() -> None:
    status = Status(state_line=True, counts=_counts())
    line = chrome_lines(status, width=len("agent (default) · model (default)"))[-1]

    assert COMPACT_HINT not in line
    assert SECTION_HINT not in line


def test_a_narrow_line_two_drops_identity_facts_whole_never_mid_field() -> None:
    # Live agent and model names are routinely longer than the sample ones.
    # At 40 columns even the unlabelled facts overflow. The turn settings must
    # survive whole; the terminal must never cut "approval ask" to "approval",
    # which reads as a broken setting rather than a narrow terminal.
    status = Status(
        agent="a-long-agent-name",
        model="a-long-model-name",
        session_id="0123456789abcdef",
        reasoning="dense",
        approval="ask",
        state_line=True,
        counts=_counts(),
    )

    line = chrome_lines(status, width=40)[-1]
    assert len(line) <= 40
    assert line == "reasoning dense · approval ask"

    # Narrower than the turn settings themselves: no half field there either.
    assert chrome_lines(status, width=10)[-1] == ""


def test_a_fresh_snapshot_repaints_the_toolbar_immediately() -> None:
    # The refresher publishes from a background thread. Waiting for the next
    # 15s refresh tick would hide the post-turn refresh; ``invalidate`` is the
    # thread-safe repaint trigger and must be called on publish.
    class _App:
        def __init__(self) -> None:
            self.invalidated = 0

        def invalidate(self) -> None:
            self.invalidated += 1

    class _Session:
        def __init__(self) -> None:
            self.app = _App()

    session = InteractiveSession(
        _Session(), status=Status(state_line=True), history_path=None
    )
    snapshot = _counts()
    session._apply_chrome(snapshot)

    assert session.status.counts == snapshot
    assert session._session.app.invalidated == 1


def test_a_failed_repaint_never_escapes_the_refresher_thread() -> None:
    class _BrokenApp:
        def invalidate(self) -> None:
            raise RuntimeError("the event loop is closed")

    class _Session:
        app = _BrokenApp()

    session = InteractiveSession(_Session(), status=Status(), history_path=None)
    session._apply_chrome(_counts())

    # The snapshot still landed; only the paint was skipped.
    assert session.status.counts == _counts()


def test_read_passes_the_live_chrome_as_the_prompt_message() -> None:
    # The message is a callable, not a snapshot: the prompt re-reads the
    # status on every render, so a switch or a fresh count repaints without
    # the session being rebuilt. The label stays on the input line, below the
    # two chrome rows.
    class _Session:
        app = None

        def __init__(self) -> None:
            self.messages: list[Any] = []

        def prompt(self, *, message: Any) -> str:
            self.messages.append(message)
            return "hello"

    status = Status(agent="dev", model="m1", state_line=True, counts=_counts())
    fake = _Session()
    session = InteractiveSession(fake, status=status, history_path=None)

    assert session.read(PromptState(prompt="lucent> ")) == "hello"

    message = fake.messages[0]
    assert callable(message)
    style, body = message()[0]
    assert style == "class:bottom-toolbar"
    assert "3 running" in body
    assert body.endswith("\n")
    assert message()[-1] == ("class:prompt", "lucent> ")


# ---------------------------------------------------------------------------
# Terminal-only
# ---------------------------------------------------------------------------


def test_no_state_line_off_a_tty(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    assert build_session(status=Status(state_line=True)) is None


def test_no_state_line_under_json(monkeypatch) -> None:
    class StreamApi:
        def submit_turn(self, **kwargs: Any):
            return iter(
                [
                    ({"type": "session", "turn_id": "turn-1"}, None),
                    ({"type": "turn_finished", "status": "completed"}, None),
                    ({"type": "done"}, None),
                ]
            )

    # Even a terminal would not be enough: --json is one object per line.
    monkeypatch.setattr(sys, "stdin", _FakeTTY())
    monkeypatch.setattr(sys, "stdout", _FakeTTY())

    out = io.StringIO()
    repl = Repl(
        api=StreamApi(),
        session_id="sess-1",
        renderer=Renderer(out, color=True, width=80, interactive=True),
        out=out,
        err=io.StringIO(),
        input_fn=lambda: "",
        interactive=True,
        json_mode=True,
        enable_history=False,
    )

    repl._setup_input()
    assert repl._input_session is None
    assert repl.run_once("hello") == 0

    output = out.getvalue()
    assert "\x1b" not in output
    for line in output.splitlines():
        assert json.loads(line)["type"]


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:  # noqa: D401 - a stream predicate
        return True


# ---------------------------------------------------------------------------
# No new wire surface
# ---------------------------------------------------------------------------


def test_the_state_line_calls_only_paths_the_panes_already_use() -> None:
    recorded: list[str] = []
    _collect_chrome_counts(_client(_payloads(), recorder=recorded))

    pane_paths = {
        # The Activity pane, directly.
        activity_pane.EVENTS_PATH,
        activity_pane.HANDOFFS_PATH,
        activity_pane.SCHEDULES_PATH,
        # `_gather_background`, which the Activity pane and `activity` share.
        activity_command.SCHEDULER_SUMMARY_PATH,
        activity_command.QUEUE_PATH,
        activity_command.QUEUE_PENDING_PATH,
        activity_command.PROPOSALS_PATH,
        activity_command.HANDOFFS_COUNT_PATH,
    }
    assert set(recorded) <= pane_paths
    # And it actually reads the ones it needs — no silent dead code.
    assert {EVENTS, HANDOFFS, QUEUE, PROPOSALS, SCHEDULER} <= set(recorded)
    # No schedules list read: the summary already carries the active count.
    assert activity_pane.SCHEDULES_PATH not in recorded


# ---------------------------------------------------------------------------
# Defect regressions: placement, width, first paint
# ---------------------------------------------------------------------------


def test_the_first_fetch_does_not_wait_for_the_interval() -> None:
    # ChromeRefresher fetches immediately on start. If that fetch waited for
    # the steady beat, `state loading` would sit on screen for 15s.
    fetched = threading.Event()

    def collect() -> ChromeCounts:
        fetched.set()
        return _counts()

    refresher = ChromeRefresher(
        collect, lambda counts: None, seconds=MIN_CHROME_REFRESH_SECONDS
    )
    refresher.start()
    try:
        assert fetched.wait(1.0)
    finally:
        refresher.stop(wait=True)


def test_the_first_fetch_fires_before_the_first_sleep() -> None:
    # Ordering, not timing: the refresher must collect once and only then
    # wait. The event it sleeps on is replaced with a recording stand-in, so
    # this is deterministic instead of racing a 15s beat.
    calls: list[ChromeCounts] = []

    def collect() -> ChromeCounts:
        calls.append(_counts())
        return _counts()

    refresher = ChromeRefresher(
        collect, lambda counts: None, seconds=CHROME_REFRESH_SECONDS
    )

    class _Clock:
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
    # The post-first-fetch cadence is unchanged: the same steady interval.
    assert clock.waits[0] == refresher.seconds == CHROME_REFRESH_SECONDS


def test_the_first_snapshot_ends_the_short_repaint_beat() -> None:
    # The application ticks at FIRST_PAINT_SECONDS until the first snapshot
    # lands, then drops to the steady interval; otherwise the repaint waits
    # for the 15s beat even though the numbers arrived in a second or two.
    class _App:
        def __init__(self) -> None:
            self.invalidated = 0
            self.refresh_interval = FIRST_PAINT_SECONDS

        def invalidate(self) -> None:
            self.invalidated += 1

    class _Session:
        def __init__(self) -> None:
            self.app = _App()
            self.refresh_interval = FIRST_PAINT_SECONDS

    session = InteractiveSession(
        _Session(), status=Status(state_line=True), history_path=None
    )
    assert FIRST_PAINT_SECONDS < MIN_CHROME_REFRESH_SECONDS

    session._apply_chrome(_counts())

    assert session._session.refresh_interval == session._steady_refresh_seconds
    assert session._session.refresh_interval >= MIN_CHROME_REFRESH_SECONDS
    assert session._session.app.refresh_interval == session._steady_refresh_seconds
    assert session._session.app.invalidated == 1


def _input_window(session: Any) -> Any:
    from prompt_toolkit.layout import Window
    from prompt_toolkit.layout.controls import BufferControl

    for container in session.layout.walk():
        content = getattr(container, "content", None)
        if (
            isinstance(container, Window)
            and isinstance(content, BufferControl)
            and content.buffer is session.default_buffer
        ):
            return container
    raise AssertionError("default buffer window not found")


@pytest.mark.skipif(os.name != "posix", reason="pseudo terminals are a POSIX facility")
def test_a_real_session_puts_the_chrome_in_the_prompt_and_leaves_the_menu_room(
    monkeypatch,
) -> None:
    # The chrome is the prompt message: prompt_toolkit paints a multi-line
    # message on the rows directly above the input, so it hugs the prompt with
    # no separate toolbar to be pushed down. The input window must stay
    # unpinned — ``dont_extend_height`` plus an explicit height capped the
    # input container and clipped the completion-menu float to one row.
    import pty

    master, slave = pty.openpty()
    stdin = os.fdopen(os.dup(slave), "r")
    stdout = os.fdopen(os.dup(slave), "w")
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    gate = threading.Event()

    def collect() -> ChromeCounts:
        gate.wait(10)
        return _counts()

    session = None
    try:
        status = Status(agent="dev", model="m1", state_line=True)
        session = build_session(status=status, chrome=collect)
        assert session is not None
        # Defect 3: the first snapshot is not hidden behind the 15s tick.
        assert session._session.refresh_interval == FIRST_PAINT_SECONDS
        assert session._session.reserve_space_for_menu == 0
        # One chrome mechanism: no separate bottom toolbar remains.
        assert session._session.bottom_toolbar is None

        message = prompt_message(status, "lucent> ")
        (style, body), label = message()
        assert style == "class:bottom-toolbar"
        assert body.endswith("\n")
        assert len(body[:-1].split("\n")) == 2
        # The label stays on the input line, after the chrome rows.
        assert label == ("class:prompt", "lucent> ")

        # The input window stretches over the rows the terminal reports, which
        # is where the completion-menu float paints.
        window = _input_window(session._session)
        assert window.dont_extend_height() is False
    finally:
        gate.set()
        if session is not None:
            session.stop_chrome()
        stdin.close()
        stdout.close()
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize("width", [80, 63, 60, 50, 40, 30, 20, 12, 5])
def test_a_known_width_never_returns_a_clipped_field(width: int) -> None:
    # Defect 2: a line clipped by the terminal cut the *value* ("approval
    # ask" -> "approval"), which reads as a broken setting.
    status = Status(
        agent="lucent-dev",
        model="deepseek-v4.1-flash:cloud",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
    )

    line = toolbar_text(status, width=width)

    assert len(line) <= width
    labels = {"agent", "model", "session", "reasoning", "approval"}
    assert not [part for part in line.split(" · ") if line and part in labels]


def test_sixty_columns_ends_line_two_on_a_complete_field() -> None:
    status = Status(
        agent="lucent-dev",
        model="deepseek-v4.1-flash:cloud",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
    )

    line = toolbar_text(status, width=60)

    assert len(line) <= 60
    assert line.split(" · ")[-1] == "approval ask"
    assert "approval" not in line.split(" · ")


def test_sixty_columns_keeps_short_names_whole() -> None:
    status = Status(
        agent="dev",
        model="m1",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
    )

    line = toolbar_text(status, width=60)

    assert line == "dev · m1 · 01234567 · reasoning low · approval ask"
    assert len(line) <= 60


def test_line_two_without_turn_settings_still_fits_a_known_width() -> None:
    # The old fallback returned the labelled facts unfitted when neither turn
    # setting was set, so the terminal clipped the session id mid-value.
    status = Status(
        agent="a-long-agent-name",
        model="a-very-very-long-model-name-here",
        session_id="0123456789abcdef",
    )

    line = toolbar_text(status, width=60)

    assert line == "a-long-agent-name · a-very-very-long-model-name-here"
    assert len(line) <= 60


@pytest.mark.parametrize("width", [80, 60, 40])
def test_line_two_keeps_only_whole_fields_at_eighty_sixty_forty(width: int) -> None:
    # A narrower terminal gives a field up entirely. A label left without its
    # value ("approval") reads as a broken setting, so no surviving segment
    # may be a truncated prefix of a real one.
    status = Status(
        agent="lucent-dev",
        model="deepseek-v4.1-flash:cloud",
        session_id="0123456789abcdef",
        reasoning="low",
        approval="ask",
    )
    full_fields = {
        "agent lucent-dev",
        "model deepseek-v4.1-flash:cloud",
        "session 01234567",
        "reasoning low",
        "approval ask",
    }

    line = toolbar_text(status, width=width)

    assert len(line) <= width
    for segment in line.split(" · "):
        head = segment.split(" ", 1)[0]
        if head in {"agent", "model", "session", "reasoning", "approval"}:
            assert segment in full_fields, f"{segment!r} is a clipped field"
