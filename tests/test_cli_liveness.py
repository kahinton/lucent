"""Liveness tests: a submitted turn must visibly do something.

Kyle reported that after submitting, nothing happened on screen until text
appeared, so the interface looked frozen. That is accurate — turns are
executed asynchronously by ``chat_turn_executor``, so there is a real gap
between the POST and the first ``text_delta``, and the renderer printed
nothing during it.

These tests pin the three properties that make the gap legible without
corrupting output: an activity line that appears during a stall and disappears
on the first token, complete silence where ANSI would corrupt a pipe or a
machine stream, and Ctrl-C during the wait cancelling the turn while the loop
survives.
"""

from __future__ import annotations

import io
import json
import time
from typing import Any

from lucent.cli.render import CLEAR_LINE, Renderer
from lucent.cli.repl import Repl, TurnInProgressError

#: How long a fake stall will wait for the indicator before failing the test.
_STALL_DEADLINE = 5.0
#: The test's repaint cadence; well under the 250 ms the spec requires.
_TEST_INTERVAL = 0.01


class TtyBuffer(io.StringIO):
    """A StringIO that claims to be a terminal."""

    def isatty(self) -> bool:  # noqa: D102 - test double
        return True


def ev(
    payload: dict[str, Any], seq: int | None = None
) -> tuple[dict[str, Any], int | None]:
    return payload, seq


def session(turn_id: str = "turn-1") -> tuple[dict[str, Any], int | None]:
    return ev({"type": "session", "session_id": "sess-1", "turn_id": turn_id}, None)


def text(value: str, seq: int | None) -> tuple[dict[str, Any], int | None]:
    return ev({"type": "text_delta", "text": value}, seq)


def finished(status: str = "completed") -> tuple[dict[str, Any], int | None]:
    return ev({"type": "turn_finished", "turn_id": "turn-1", "status": status}, None)


def done() -> tuple[dict[str, Any], int | None]:
    return ev({"type": "done"}, None)


class FakeApi:
    """A transport double whose ``submit_turn`` is whatever the test supplies."""

    def __init__(self, *, submit: Any = None) -> None:
        self._submit = submit
        self.submitted: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    def submit_turn(self, **kwargs: Any):
        self.submitted.append(kwargs)
        return self._submit(kwargs)

    def resume_turn(self, **kwargs: Any):  # pragma: no cover - not reached
        raise AssertionError("resume_turn should not be called in these tests")

    def cancel_turn(self, turn_id: str) -> None:
        self.cancelled.append(turn_id)

    def resolve_interaction(self, request_id: str, **kwargs: Any) -> None:
        raise AssertionError("no interaction expected")


class Lines:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)

    def __call__(self) -> str:
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


def make_repl(
    api: FakeApi,
    *,
    stream: io.StringIO,
    lines: list[str] | None = None,
    interactive: bool = True,
    json_mode: bool = False,
    color: bool = True,
) -> Repl:
    renderer = Renderer(
        stream,
        color=color,
        width=80,
        interactive=interactive,
        wait_interval=_TEST_INTERVAL,
    )
    return Repl(
        api=api,
        session_id="sess-1",
        renderer=renderer,
        out=stream,
        err=io.StringIO(),
        input_fn=Lines(lines or []),
        interactive=interactive,
        json_mode=json_mode,
        enable_history=False,
    )


def wait_for(stream: io.StringIO, needle: str, *, count: int = 1) -> None:
    """Block until *stream* contains *count* copies of *needle*.

    Deterministic in both directions: it fails loudly rather than silently
    proceeding when the indicator never repaints.
    """
    deadline = time.monotonic() + _STALL_DEADLINE
    while stream.getvalue().count(needle) < count:
        if time.monotonic() > deadline:
            raise AssertionError(
                f"{needle!r} did not reach {count} occurrences; "
                f"got: {stream.getvalue()!r}"
            )
        time.sleep(0.005)


# ---------------------------------------------------------------------------
# The activity line
# ---------------------------------------------------------------------------


def test_indicator_appears_during_a_stall_and_clears_on_first_token() -> None:
    stream = TtyBuffer()

    def submit(_kwargs: dict[str, Any]):
        yield session()
        # The turn is now submitted but the first token has not arrived. Wait
        # for the indicator to paint at least twice, so a single lucky tick
        # cannot pass this test.
        wait_for(stream, "working ", count=2)
        yield text("hello\n", 1)
        yield finished()
        yield done()

    repl = make_repl(FakeApi(submit=submit), stream=stream)

    assert repl.run_once("hi") == 0
    raw = stream.getvalue()

    # It appeared, and it repainted (at least every 250 ms in production).
    assert raw.count("working ") >= 2
    assert "hello" in raw
    # It was erased before the first token was written, so the reply is not
    # printed on top of a status line.
    assert raw.rindex(CLEAR_LINE) < raw.index("hello")
    # And it is gone from the final visible line.
    assert "working" not in raw.rsplit("\r", 1)[-1]


def test_indicator_line_reports_elapsed_seconds() -> None:
    assert Renderer.waiting_text(1.23) == "working 1.2s"
    assert Renderer.waiting_text(0) == "working 0.0s"
    assert Renderer.waiting_text(-5) == "working 0.0s"


def test_indicator_keeps_running_through_a_session_event() -> None:
    """The handshake is transport state; the person is still waiting."""
    stream = TtyBuffer()
    repl = make_repl(FakeApi(submit=lambda _k: iter([session()])), stream=stream)
    renderer = repl.renderer

    renderer.start_waiting()
    try:
        renderer.handle(session()[0])
        wait_for(stream, "working ")
        assert renderer._waiting is True
    finally:
        renderer.stop_waiting()
    assert renderer._waiting is False


# ---------------------------------------------------------------------------
# Inert where it would corrupt output
# ---------------------------------------------------------------------------


def test_no_ansi_or_carriage_returns_when_stdout_is_not_a_tty() -> None:
    stream = io.StringIO()
    renderer = Renderer(
        stream, color=True, width=0, interactive=False, wait_interval=_TEST_INTERVAL
    )
    assert renderer.liveness_enabled() is False

    # Even an explicit request paints nothing: a pipe has no cursor to return
    # to, so a repaint would be carriage-return spam.
    renderer.start_waiting()
    time.sleep(_TEST_INTERVAL * 2)
    renderer.stop_waiting()

    assert stream.getvalue() == ""


def test_non_tty_turn_with_a_stall_stays_plain() -> None:
    stream = io.StringIO()

    def submit(_kwargs: dict[str, Any]):
        yield session()
        time.sleep(_TEST_INTERVAL * 3)
        yield text("answer\n", 1)
        yield finished()
        yield done()

    repl = make_repl(
        FakeApi(submit=submit), stream=stream, interactive=False, color=False
    )

    assert repl.run_once("hi") == 0
    raw = stream.getvalue()
    assert "answer" in raw
    assert "\x1b" not in raw
    assert "\r" not in raw


def test_json_mode_emits_only_json_objects_with_seq() -> None:
    """The activity line must never leak into a machine-readable stream."""
    stream = TtyBuffer()

    def submit(_kwargs: dict[str, Any]):
        yield session()
        # A real stall of several repaint intervals. The indicator is expected
        # to stay silent here, so the test waits on the clock rather than on it.
        time.sleep(_TEST_INTERVAL * 5)
        yield text("hi", 1)
        yield finished()
        yield done()

    repl = make_repl(FakeApi(submit=submit), stream=stream, json_mode=True)

    assert repl.run_once("hi") == 0
    raw = stream.getvalue()
    assert "working" not in raw
    assert "\x1b" not in raw
    assert "\r" not in raw
    lines = [json.loads(line) for line in raw.splitlines()]
    assert [item["type"] for item in lines] == [
        "session",
        "text_delta",
        "turn_finished",
        "done",
    ]
    # ``seq`` is always present, even on frames with no id.
    assert all("seq" in item for item in lines)
    assert lines[0]["seq"] is None
    assert lines[1]["seq"] == 1


# ---------------------------------------------------------------------------
# Interruptibility
# ---------------------------------------------------------------------------


def test_ctrl_c_during_the_wait_cancels_and_the_loop_continues() -> None:
    stream = TtyBuffer()
    turns = [
        # Turn one: the session arrives, then the stream stalls in the wait.
        # Ctrl-C here is the report's scenario — the user pressing the only
        # affordance the frozen screen offered.
        None,
        [session("turn-2"), text("second reply", 2), finished(), done()],
    ]

    def submit(_kwargs: dict[str, Any]):
        fixture = turns.pop(0)
        if fixture is not None:
            return iter(fixture)

        def stalled():
            yield session("turn-1")
            wait_for(stream, "working ")
            raise KeyboardInterrupt()

        return stalled()

    api = FakeApi(submit=submit)
    repl = make_repl(
        api, stream=stream, lines=["first message", "second message", "/quit"]
    )

    assert repl.run() == 0
    output = stream.getvalue()

    # The turn was cancelled through the endpoint, not merely abandoned.
    assert api.cancelled == ["turn-1"]
    assert "Cancelled." in output
    # The loop survived: the next message was submitted and answered.
    assert [call["text"] for call in api.submitted] == ["first message", "second message"]
    assert "second reply" in output
    # And the activity line did not survive the interruption.
    assert "working" not in output.rsplit("\r", 1)[-1]


# ---------------------------------------------------------------------------
# The footer
# ---------------------------------------------------------------------------


def test_footer_reports_elapsed_state_and_how_to_continue() -> None:
    stream = TtyBuffer()
    renderer = Renderer(stream, color=True, width=80, interactive=True)

    renderer.turn_footer(1.23, outcome="ok", oneshot=False)
    footer = stream.getvalue()

    assert "turn 1.2s" in footer
    assert "completed" in footer
    assert "type a message to continue" in footer
    assert "Ctrl-D to exit" in footer
    assert "\x1b[2m" in footer  # dim


def test_footer_marks_a_cancelled_turn() -> None:
    stream = TtyBuffer()
    renderer = Renderer(stream, color=True, width=80, interactive=True)

    renderer.turn_footer(0.4, outcome="cancelled", status="cancelled")

    assert "cancelled" in stream.getvalue()


def test_footer_omits_the_continue_hint_for_a_one_shot_turn() -> None:
    stream = TtyBuffer()
    renderer = Renderer(stream, color=True, width=80, interactive=True)

    renderer.turn_footer(0.4, outcome="ok", oneshot=True)
    footer = stream.getvalue()

    assert "turn 0.4s" in footer
    assert "completed" in footer
    assert "Ctrl-D" not in footer


def test_footer_is_absent_on_a_non_tty() -> None:
    stream = io.StringIO()
    renderer = Renderer(stream, color=False, width=0, interactive=False)

    renderer.turn_footer(1.0, outcome="ok")

    assert stream.getvalue() == ""


def test_no_footer_when_the_turn_never_started() -> None:
    """A rejected submit is not a turn; it gets no summary line."""

    def submit(_kwargs: dict[str, Any]):
        raise TurnInProgressError(
            "A turn is already running for this session.",
            status_code=409,
            payload={"detail": "A turn is already running"},
        )

    stream = TtyBuffer()
    repl = make_repl(FakeApi(submit=submit), stream=stream)

    assert repl.run_once("hi") == 1
    output = stream.getvalue()
    assert "turn " not in output
    assert "completed" not in output


def test_footer_after_a_started_turn() -> None:
    stream = TtyBuffer()
    repl = make_repl(
        FakeApi(submit=lambda _k: iter([session(), text("done here\n", 1), finished(), done()])),
        stream=stream,
    )

    assert repl.run_once("hi") == 0
    output = stream.getvalue()
    assert "done here" in output
    assert "turn " in output
    assert "completed" in output
    # Footer comes after the reply, not before it.
    assert output.rindex("turn ") > output.index("done here")
