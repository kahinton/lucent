"""Tests for the chat renderer.

Everything here is driven from recorded fixture event streams — no server, no
network. The assertions that matter most are the raw bytes: a non-TTY stream
must contain no ANSI escape sequence at all, and the resume fixture must print
the assistant's text exactly once even though ``text_delta`` and a synthesized
``message`` both carry it.
"""

from __future__ import annotations

import io
import json

import pytest

from lucent.cli.render import CLEAR_LINE, REVERSE, Renderer, write_json_event


class TtyBuffer(io.StringIO):
    """A StringIO that claims to be a terminal."""

    def isatty(self) -> bool:  # noqa: D102 - test double
        return True


def _renderer(
    *,
    color: bool = False,
    width: int = 0,
    interactive: bool = False,
) -> tuple[Renderer, io.StringIO]:
    stream = io.StringIO()
    renderer = Renderer(
        stream, color=color, width=width, interactive=interactive
    )
    return renderer, stream


def _ev(event_type: str, **fields: object) -> dict[str, object]:
    return {"type": event_type, **fields}


# ---------------------------------------------------------------------------
# Plain bytes
# ---------------------------------------------------------------------------


def _full_fixture() -> list[dict[str, object]]:
    return [
        _ev("session", session_id="s", turn_id="t"),
        _ev("text_delta", text="Here is the answer.\n\n```python\nprint('hi')\n```\n"),
        _ev("tool_call", tool="shell", input={"command": "ls -la"}),
        _ev("tool_result", tool="shell", output="file-a\nfile-b"),
        _ev("reasoning", text="checking the directory"),
        _ev("error", error="something broke"),
        _ev("subagent_report", headline="Delegated task finished"),
        _ev(
            "tool_approval_request",
            request_id="r1",
            tool="shell",
            input={"command": "rm -rf build"},
            risk="high",
        ),
        _ev(
            "user_question",
            request_id="r2",
            header="Deploy",
            question="Which environment?",
            choices=["staging", "production"],
        ),
        _ev("tool_approval_result", tool="shell", decision="deny"),
        _ev("user_question_result", answered=True),
        _ev("usage"),
        _ev("turn_finished", status="cancelled"),
        _ev("done"),
    ]


def test_non_tty_output_contains_zero_ansi_escape_bytes() -> None:
    renderer, stream = _renderer()
    for event in _full_fixture():
        renderer.handle(event)
    renderer.finish()

    raw = stream.getvalue().encode("utf-8")
    assert b"\x1b" not in raw
    # And it really did render the content, rather than nothing.
    assert "Here is the answer." in stream.getvalue()
    assert "→ shell" in stream.getvalue()


def test_no_color_env_suppresses_ansi_on_a_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    stream = TtyBuffer()
    renderer = Renderer(stream)
    renderer.handle(_ev("text_delta", text="hello\n"))
    renderer.handle(_ev("error", error="boom"))
    renderer.finish()

    assert renderer.color is False
    assert "\x1b" not in stream.getvalue()


def test_color_flag_off_suppresses_ansi_on_a_tty() -> None:
    stream = TtyBuffer()
    renderer = Renderer(stream, color=False)
    renderer.handle(_ev("tool_call", tool="shell", input={"command": "ls"}))
    renderer.finish()

    assert "\x1b" not in stream.getvalue()


def test_no_color_env_is_ignored_when_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "")
    stream = TtyBuffer()
    renderer = Renderer(stream)
    assert renderer.color is True


# ---------------------------------------------------------------------------
# Code fences and tool chips
# ---------------------------------------------------------------------------


def test_fenced_code_block_has_a_visible_frame() -> None:
    renderer, stream = _renderer()
    renderer.handle(
        _ev(
            "text_delta",
            text="Before.\n```python\nprint('hi')\n```\nAfter.\n",
        )
    )
    renderer.finish()
    output = stream.getvalue()

    assert "Before." in output
    assert "  ╭" in output
    assert "python" in output
    assert "  │ print('hi')" in output
    assert "  ╰" in output
    assert "After." in output
    # The raw fence marker is consumed by the frame, not printed.
    assert "```" not in output


def test_tool_call_and_result_are_one_line_chips() -> None:
    renderer, stream = _renderer()
    renderer.handle(
        _ev(
            "tool_call",
            tool="shell",
            input={"command": "git status --short and-a-very-long-tail"},
        )
    )
    renderer.handle(
        _ev("tool_result", tool="shell", output="M file.py\n?? new.py")
    )
    renderer.finish()
    output = stream.getvalue()
    lines = [line for line in output.splitlines() if line.strip()]

    assert len(lines) == 2
    assert "→ shell" in lines[0]
    assert "git status" in lines[0]
    assert "← shell" in lines[1]
    assert "M file.py" in lines[1]


def test_chip_truncates_to_terminal_width() -> None:
    renderer, stream = _renderer(width=40)
    renderer.handle(
        _ev("tool_call", tool="shell", input="x" * 200)
    )
    renderer.finish()
    lines = stream.getvalue().splitlines()
    assert lines
    assert len(lines[0]) <= 40


def test_text_wraps_at_the_real_width() -> None:
    renderer, stream = _renderer(width=20)
    renderer.handle(
        _ev("text_delta", text="alpha beta gamma delta epsilon zeta eta\n")
    )
    renderer.finish()
    for line in stream.getvalue().splitlines():
        assert len(line) <= 20


# ---------------------------------------------------------------------------
# The resume trap
# ---------------------------------------------------------------------------


def test_resume_message_after_identical_deltas_prints_text_once() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("text_delta", text="Hello wor"))
    renderer.handle(_ev("message", text="Hello world"))
    renderer.finish()

    assert stream.getvalue().count("Hello world") == 1
    assert "Hello worHello" not in stream.getvalue()


def test_resume_message_equal_to_deltas_prints_once() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("text_delta", text="Hello world"))
    renderer.handle(_ev("message", text="Hello world"))
    renderer.finish()

    assert stream.getvalue().count("Hello world") == 1


def test_resume_message_without_deltas_renders_full_text() -> None:
    """A resumed cursor has no replayed deltas; the message is the turn."""
    renderer, stream = _renderer()
    renderer.handle(_ev("text_delta", text="Old text from a previous segment."))
    # Simulate a fresh renderer attaching after a resume: it receives only the
    # synthesized message, which must not be treated as a duplicate.
    resumed, resumed_stream = _renderer()
    resumed.handle(_ev("message", text="Full assistant reply."))
    resumed.handle(_ev("turn_finished", status="completed"))
    resumed.finish()

    assert "Full assistant reply." in resumed_stream.getvalue()
    assert resumed_stream.getvalue().count("Full assistant reply.") == 1
    # And the original renderer still has its own text intact.
    assert "Old text" in stream.getvalue()


def test_divergent_message_after_deltas_does_not_double_streamed_text() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("text_delta", text="Streamed answer."))
    renderer.handle(_ev("message", text="A completely different rendering."))
    renderer.finish()
    output = stream.getvalue()

    assert output.count("Streamed answer.") == 1
    assert "completely different" not in output


# ---------------------------------------------------------------------------
# Distinct treatments
# ---------------------------------------------------------------------------


def test_reasoning_is_distinct_and_shown_once_per_block() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("reasoning", text="step one "))
    renderer.handle(_ev("reasoning", text="step two"))
    renderer.handle(_ev("text_delta", text="answer\n"))
    renderer.finish()
    output = stream.getvalue()

    assert output.count("thinking:") == 1
    assert "step one step two" in output


def test_error_and_delegated_work_are_distinct() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("error", error="permission denied"))
    renderer.handle(
        _ev(
            "subagent_report",
            headline="Background request finished",
            body="The task completed and the result was approved.",
        )
    )
    renderer.finish()
    output = stream.getvalue()

    assert "error: permission denied" in output
    assert "[delegated work] Background request finished" in output
    assert "The task completed" in output


def test_interaction_cards_show_actionable_content() -> None:
    renderer, stream = _renderer()
    renderer.handle(
        _ev(
            "tool_approval_request",
            request_id="r1",
            tool="shell",
            input={"command": "rm -rf build"},
            risk="high",
        )
    )
    renderer.handle(
        _ev(
            "user_question",
            request_id="r2",
            header="Deploy",
            questions=[
                {
                    "question": "Which environment?",
                    "choices": [
                        {"label": "staging", "recommended": True},
                        {"label": "production", "recommended": False},
                    ],
                    "allow_free_form": False,
                }
            ],
        )
    )
    renderer.finish()
    output = stream.getvalue()

    assert "tool approval: shell" in output
    assert "risk high" in output
    assert "rm -rf build" in output
    assert "question: Deploy" in output
    assert "Which environment?" in output
    assert "1) staging (recommended)" in output


def test_terminal_status_notes() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("turn_finished", status="cancelled"))
    renderer.handle(_ev("turn_finished", status="interrupted"))
    renderer.handle(_ev("turn_finished", status="failed"))
    renderer.finish()
    output = stream.getvalue()

    assert "Stopped." in output
    assert "interrupted" in output.lower()
    assert "Turn failed." in output


# ---------------------------------------------------------------------------
# JSON event envelope
# ---------------------------------------------------------------------------


def test_json_event_envelope_is_stable() -> None:
    stream = io.StringIO()
    write_json_event(stream, _ev("text_delta", text="hi"), 7)
    write_json_event(stream, _ev("turn_finished", status="completed"), None)

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert lines[0] == {"seq": 7, "text": "hi", "type": "text_delta"}
    assert lines[1] == {"seq": None, "status": "completed", "type": "turn_finished"}
    assert set(lines[0]) == {"seq", "type", "text"}
    assert set(lines[1]) == {"seq", "type", "status"}


# ---------------------------------------------------------------------------
# Mid-turn visibility: tools report as they start and finish
# ---------------------------------------------------------------------------


def test_tool_result_reports_client_measured_duration() -> None:
    stream = io.StringIO()
    times = iter([10.0, 11.4])
    renderer = Renderer(
        stream, color=False, width=0, interactive=False, clock=lambda: next(times)
    )
    renderer.handle(_ev("tool_call", tool="shell", input={"command": "ls"}))
    renderer.handle(_ev("tool_result", tool="shell", output="file-a"))
    renderer.finish()
    result_line = [line for line in stream.getvalue().splitlines() if "← shell" in line][0]

    assert "1.4s" in result_line
    assert "ok" in result_line
    assert "file-a" in result_line


def test_tool_result_marks_a_direct_error() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("tool_call", tool="shell", input={"command": "false"}))
    renderer.handle(
        _ev("tool_result", tool="shell", output="Error: permission denied")
    )
    renderer.finish()
    result_line = [line for line in stream.getvalue().splitlines() if "← shell" in line][0]

    assert "error" in result_line
    assert "· ok" not in result_line


def test_tool_result_does_not_mistake_quoted_error_text_for_failure() -> None:
    renderer, stream = _renderer()
    renderer.handle(
        _ev("tool_result", tool="grep", output="main.py: TODO handle error: retry")
    )
    renderer.finish()
    result_line = [line for line in stream.getvalue().splitlines() if "← grep" in line][0]

    # Classified ok; the word "error" in the quoted file text is not a status.
    assert "  ← grep  ok  " in result_line


def test_tool_result_without_a_matching_call_still_completes() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("tool_result", tool="shell", output="output only"))
    renderer.finish()
    result_line = [line for line in stream.getvalue().splitlines() if "← shell" in line][0]

    assert "ok" in result_line
    assert "s ·" not in result_line


def test_tool_arguments_are_truncated_even_without_a_terminal_width() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("tool_call", tool="edit", input={"content": "x" * 5000}))
    renderer.finish()
    line = stream.getvalue().splitlines()[0]

    assert "…" in line
    assert len(line) < 300


# ---------------------------------------------------------------------------
# Reasoning is live, dim, and one line
# ---------------------------------------------------------------------------


def test_reasoning_is_repainted_in_place_as_one_line_on_a_tty() -> None:
    stream = TtyBuffer()
    renderer = Renderer(stream, color=True, width=80, interactive=True)
    renderer.handle(_ev("reasoning", text="first part "))
    renderer.handle(_ev("reasoning", text="second part"))
    renderer.handle(_ev("text_delta", text="answer\n"))
    renderer.finish()
    output = stream.getvalue()

    # Reasoning is painted before the answer, not at turn end.
    assert output.index("thinking:") < output.index("answer")
    # It repainted in place: one visible line, not one line per delta.
    final_frame = output.split(CLEAR_LINE)[-1]
    assert final_frame.count("thinking:") == 1
    assert "first part second part" in final_frame
    assert "\x1b[2m" in output  # still dim


def test_reasoning_precedes_the_answer_on_a_pipe() -> None:
    renderer, stream = _renderer()
    renderer.handle(_ev("reasoning", text="considering"))
    renderer.handle(_ev("text_delta", text="the answer\n"))
    renderer.finish()
    output = stream.getvalue()

    assert output.index("thinking:") < output.index("the answer")
    assert output.count("thinking:") == 1


def test_reasoning_does_not_repaint_when_colour_is_off() -> None:
    """``--no-color``/``NO_COLOR``: no cursor tricks, one plain line."""
    stream = TtyBuffer()
    renderer = Renderer(stream, color=False, width=80, interactive=True)
    renderer.handle(_ev("reasoning", text="first "))
    renderer.handle(_ev("reasoning", text="second"))
    renderer.handle(_ev("text_delta", text="answer\n"))
    renderer.finish()
    output = stream.getvalue()

    assert "\x1b" not in output
    assert "\r" not in output
    assert output.count("thinking:") == 1
    assert "first second" in output


# ---------------------------------------------------------------------------
# Interaction cards demand attention and state the keys
# ---------------------------------------------------------------------------


def test_approval_card_states_the_required_keystrokes() -> None:
    renderer, stream = _renderer()
    renderer.handle(
        _ev("tool_approval_request", request_id="r", tool="shell", input="ls")
    )
    renderer.finish()
    output = stream.getvalue()

    assert "keys:" in output
    assert "y approve" in output
    assert "a always" in output
    assert "Enter deny" in output


def test_question_card_states_the_required_keystrokes() -> None:
    renderer, stream = _renderer()
    renderer.handle(
        _ev(
            "user_question",
            request_id="r",
            header="Deploy",
            questions=[{"question": "Which?", "choices": ["a", "b"]}],
        )
    )
    renderer.finish()
    output = stream.getvalue()

    assert "keys:" in output
    assert "number chooses" in output


def test_interaction_card_title_uses_reverse_video_on_a_tty() -> None:
    stream = TtyBuffer()
    renderer = Renderer(stream, color=True, width=80, interactive=True)
    renderer.handle(
        _ev("tool_approval_request", request_id="r", tool="shell", input="ls")
    )
    renderer.finish()
    output = stream.getvalue()

    assert REVERSE in output
    assert "\x1b[7m  ╭─ tool approval: shell" in output

