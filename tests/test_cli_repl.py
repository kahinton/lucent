"""Tests for the interactive chat loop and the chat transport.

No live server: the loop is driven by recorded fixture event streams through a
fake transport, and the transport itself is exercised with ``httpx`` mock
transports. The scenarios pinned here are the ones that break a naive client —
resume cursors with a ``usage`` hole, Ctrl-C cancelling a turn without killing
the session, slash commands staying local, and closed stdin denying an
approval instead of hanging or auto-approving.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from lucent.cli.client import ApiError
from lucent.cli.commands.chat import (
    ChatApi,
    SessionStore,
    SseParser,
    add_parser,
    resolve_session,
)
from lucent.cli.config import CliConfig
from lucent.cli.render import BannerInfo, Renderer
from lucent.cli.repl import (
    COMMAND_TABLE,
    HELP_COMMANDS,
    Repl,
    StreamInterruptedError,
    TurnInProgressError,
    TurnStream,
    banner_affordance,
    help_text,
)

# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


def ev(payload: dict[str, Any], seq: int | None = None) -> tuple[dict[str, Any], int | None]:
    return payload, seq


def session(turn_id: str = "turn-1") -> tuple[dict[str, Any], int | None]:
    return ev({"type": "session", "session_id": "sess-1", "turn_id": turn_id}, None)


def finished(status: str = "completed") -> tuple[dict[str, Any], int | None]:
    return ev({"type": "turn_finished", "turn_id": "turn-1", "status": status}, None)


def done() -> tuple[dict[str, Any], int | None]:
    return ev({"type": "done"}, None)


def text(value: str, seq: int | None) -> tuple[dict[str, Any], int | None]:
    return ev({"type": "text_delta", "text": value}, seq)


def message(value: str) -> tuple[dict[str, Any], int | None]:
    return ev({"type": "message", "text": value}, None)


def raising(source: list[tuple[dict[str, Any], int | None]], error: BaseException):
    def generator():
        yield from source
        raise error

    return generator()


class FakeApi:
    """A transport double that records calls and replays fixture frames."""

    def __init__(
        self,
        *,
        submit: Any = None,
        resume: Any = None,
    ) -> None:
        self._submit = submit
        self._resume = resume
        self.submitted: list[dict[str, Any]] = []
        self.resumed: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self.resolved: list[tuple[str, dict[str, Any]]] = []
        self.created: list[dict[str, Any]] = []
        self.get_turn_calls: list[str] = []
        self.list_calls: list[dict[str, Any]] = []
        self.missing: set[str] = set()
        self.list_payload: Any = {"items": []}
        self.create_payload: Any = {"id": "created-1"}

    def submit_turn(self, **kwargs: Any):
        self.submitted.append(kwargs)
        if self._submit is None:
            return iter([])
        if callable(self._submit):
            return self._submit(kwargs)
        return iter(self._submit)

    def resume_turn(self, **kwargs: Any):
        self.resumed.append(kwargs)
        if self._resume is None:
            raise AssertionError("resume_turn called but no resume fixture was provided")
        if callable(self._resume):
            return self._resume(kwargs)
        return iter(self._resume)

    def cancel_turn(self, turn_id: str) -> None:
        self.cancelled.append(turn_id)

    def resolve_interaction(self, request_id: str, **kwargs: Any) -> None:
        self.resolved.append((request_id, kwargs))

    def create_session(self, **kwargs: Any) -> Any:
        self.created.append(kwargs)
        return self.create_payload

    def get_turn(self, session_id: str) -> None:
        self.get_turn_calls.append(session_id)
        if session_id in self.missing:
            raise ApiError(
                "Chat session not found",
                status_code=404,
                payload={"detail": "Chat session not found"},
            )
        return None

    def list_sessions(self, **kwargs: Any) -> Any:
        self.list_calls.append(kwargs)
        return self.list_payload


class Lines:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.reads = 0

    def __call__(self) -> str:
        if not self.lines:
            raise EOFError
        self.reads += 1
        return self.lines.pop(0)


def make_repl(
    api: FakeApi,
    *,
    lines: list[str] | None = None,
    json_mode: bool = False,
    interactive: bool = False,
    store: Any = None,
    session_id: str = "sess-1",
) -> tuple[Repl, io.StringIO, io.StringIO]:
    out = io.StringIO()
    err = io.StringIO()
    renderer = Renderer(out, color=False, width=0, interactive=interactive)
    repl = Repl(
        api=api,
        session_id=session_id,
        renderer=renderer,
        out=out,
        err=err,
        input_fn=Lines(lines or []),
        interactive=interactive,
        json_mode=json_mode,
        store=store,
        enable_history=False,
    )
    return repl, out, err


# ---------------------------------------------------------------------------
# Streaming transport
# ---------------------------------------------------------------------------


def test_sse_parser_handles_partial_lines_across_reads() -> None:
    parser = SseParser()
    assert parser.feed('id: 12\ndata: {"type": "text_del') == []
    frames = parser.feed('ta", "text": "hi"}\n\n')

    assert len(frames) == 1
    assert frames[0].event_id == 12
    assert json.loads(frames[0].data) == {"type": "text_delta", "text": "hi"}


def test_sse_parser_handles_crlf_and_multiline_data() -> None:
    parser = SseParser()
    frames = parser.feed("id: 3\r\ndata: line one\r\ndata: line two\r\n\r\n")

    assert len(frames) == 1
    assert frames[0].event_id == 3
    assert frames[0].data == "line one\nline two"


def test_chat_api_resume_sends_last_event_id_header() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = request.headers
        seen["url"] = request.url
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'id: 5\ndata: {"type": "text_delta", "text": "hi"}\n\n',
        )

    config = CliConfig(host="http://test", api_key="hs_test")
    api = ChatApi(config, transport=httpx.MockTransport(handler))
    frames = list(
        api.resume_turn(session_id="sess-1", turn_id="turn-1", last_event_id=4)
    )

    assert frames == [({"type": "text_delta", "text": "hi"}, 5)]
    assert seen["headers"]["last-event-id"] == "4"
    assert seen["url"].params["turn_id"] == "turn-1"
    # The cursor travels in the header, which the server prefers; it is not
    # duplicated into after_seq.
    assert "after_seq" not in seen["url"].params


def test_chat_api_submit_maps_409_without_error_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # The X-Lucent-Error-Code header is deliberately absent: it is not
        # reliably delivered for non-redirect errors.
        return httpx.Response(
            409,
            json={"detail": "A turn is already running for this conversation"},
        )

    config = CliConfig(host="http://test", api_key="hs_test")
    api = ChatApi(config, transport=httpx.MockTransport(handler))

    with pytest.raises(TurnInProgressError) as excinfo:
        list(api.submit_turn(session_id="sess-1", text="hi"))

    assert "already running" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Cursor gaps and resume
# ---------------------------------------------------------------------------


def test_turn_stream_resumes_on_last_received_id_across_a_usage_gap() -> None:
    api = FakeApi(
        submit=raising(
            [
                session(),
                text("Hello ", 1),
                text("there ", 2),
            ],
            StreamInterruptedError("socket closed"),
        ),
        resume=[
            # seq 3 was a ``usage`` row and never reached this viewer; the gap
            # is normal and must not stop the resume.
            text("world", 4),
            message("Hello there world"),
            finished(),
            done(),
        ],
    )
    repl, out, _ = make_repl(api)
    assert repl.run_once("hi") == 0

    assert len(api.resumed) == 1
    assert api.resumed[0]["turn_id"] == "turn-1"
    assert api.resumed[0]["last_event_id"] == 2
    assert out.getvalue().count("Hello there world") == 1


def test_turn_stream_resumes_on_a_received_id_not_the_next_one() -> None:
    api = FakeApi(
        submit=raising(
            [
                session(),
                text("one ", 1),
                text("two ", 2),
                text("three ", 4),
            ],
            StreamInterruptedError("socket closed"),
        ),
        resume=[finished(), done()],
    )
    stream = TurnStream(
        api,
        session_id="sess-1",
        text="hi",
        sleep=lambda seconds: None,
    )
    list(stream.events())

    # 4 was received (3 was a skipped usage row). Resume from 4, not 5.
    assert api.resumed[0]["last_event_id"] == 4


def test_dropped_done_after_finished_is_not_a_failure() -> None:
    api = FakeApi(
        submit=raising(
            [session(), message("complete answer"), finished()],
            StreamInterruptedError("closed before done"),
        )
    )
    repl, out, _ = make_repl(api)

    assert repl.run_once("hi") == 0
    assert api.resumed == []
    assert "complete answer" in out.getvalue()


def test_turn_stream_gives_up_after_too_many_resumes() -> None:
    api = FakeApi(
        submit=raising([session(), text("partial", 1)], StreamInterruptedError("closed")),
        resume=raising([], StreamInterruptedError("closed again")),
    )
    stream = TurnStream(
        api,
        session_id="sess-1",
        text="hi",
        max_resumes=2,
        sleep=lambda seconds: None,
    )

    with pytest.raises(StreamInterruptedError):
        list(stream.events())
    assert len(api.resumed) == 2


# ---------------------------------------------------------------------------
# Slash commands and Ctrl-C
# ---------------------------------------------------------------------------


def test_slash_commands_are_handled_locally_and_never_sent() -> None:
    api = FakeApi()
    repl, out, _ = make_repl(
        api,
        lines=[
            "/help",
            "/clear",
            "/model test-model",
            "/agent test-agent",
            "/session",
            "/session new",
            "/bogus",
            "/quit",
        ],
    )

    assert repl.run() == 0
    assert api.submitted == []
    output = out.getvalue()
    assert "/help" in output
    assert "model: test-model" in output
    assert "agent: test-agent" in output
    assert "session: sess-1" in output
    assert "new session: created-1" in output
    assert "Unknown command /bogus" in output
    # /clear must not emit cursor control on a non-TTY.
    assert "\x1b" not in output


def test_help_output_covers_every_registered_slash_command() -> None:
    """``/help`` is generated from the table, and the table is what runs.

    Every registered command's name, call form and one-liner must appear in
    the help — and driving each of them must never fall through to "Unknown
    command", which is how a table row without a handler shows up.
    """
    text = help_text()
    for command in COMMAND_TABLE:
        assert command.name in text
        assert command.usage in text
        assert command.summary in text

    # The dispatcher and the table agree: one line per registered command,
    # none of them unknown, none of them sent to the model.
    api = FakeApi()
    repl, out, _ = make_repl(
        api,
        lines=[command.name for command in COMMAND_TABLE] + ["/quit"],
    )
    assert repl.run() == 0
    assert api.submitted == []
    assert "Unknown command" not in out.getvalue()
    assert HELP_COMMANDS == frozenset(command.name for command in COMMAND_TABLE)


def test_banner_hint_is_generated_from_the_command_table(monkeypatch) -> None:
    """Renaming the help command renames the banner hint with it."""
    from lucent.cli import repl as repl_module

    monkeypatch.setattr(repl_module, "HELP_COMMAND", "/assist")
    assert banner_affordance().startswith("/assist for commands · ")


def test_the_banner_prints_the_generated_affordance() -> None:
    api = FakeApi()
    out = io.StringIO()
    renderer = Renderer(out, color=False, width=0, interactive=True)
    repl = Repl(
        api=api,
        session_id="sess-1",
        renderer=renderer,
        out=out,
        err=io.StringIO(),
        input_fn=Lines(["/quit"]),
        interactive=True,
        enable_history=False,
        banner=BannerInfo(version="9.9", host="host", identity="me"),
    )

    assert repl.run() == 0
    assert banner_affordance() in out.getvalue()


def test_ctrl_c_cancels_the_turn_and_leaves_the_session_usable() -> None:
    sources = [
        raising(
            [session("turn-1"), text("partial answer", 1)],
            KeyboardInterrupt(),
        ),
        [session("turn-2"), message("second reply"), finished(), done()],
    ]

    def submit(kwargs: dict[str, Any]):
        return iter(sources.pop(0))

    api = FakeApi(submit=submit)
    repl, out, _ = make_repl(api, lines=["first message", "second message", "/quit"])

    assert repl.run() == 0
    assert [call["text"] for call in api.submitted] == ["first message", "second message"]
    assert api.cancelled == ["turn-1"]
    assert "Cancelled." in out.getvalue()
    assert "second reply" in out.getvalue()


def test_json_mode_local_notices_stay_json() -> None:
    api = FakeApi()
    repl, out, _ = make_repl(api, lines=["/model m2", "/bogus", "/quit"], json_mode=True)

    assert repl.run() == 0
    assert api.submitted == []
    notices = [json.loads(line) for line in out.getvalue().splitlines()]
    assert notices
    assert all(item["type"] == "client_notice" for item in notices)
    assert any("model: m2" in item["message"] for item in notices)
    assert "\x1b" not in out.getvalue()


def test_ctrl_d_exits_cleanly() -> None:
    api = FakeApi()
    repl, _, _ = make_repl(api, lines=[])

    assert repl.run() == 0
    assert api.submitted == []


def test_multiline_input_with_backslash_continuation() -> None:
    api = FakeApi(
        submit=[session(), message("ok"), finished(), done()],
    )
    repl, _, _ = make_repl(
        api,
        lines=["line one \\", "line two", "/quit"],
    )

    assert repl.run() == 0
    assert api.submitted[0]["text"] == "line one\nline two"


# ---------------------------------------------------------------------------
# Prompt states
# ---------------------------------------------------------------------------


def test_prompt_states_are_visibly_distinct() -> None:
    api = FakeApi()
    repl, _, _ = make_repl(api, interactive=True)

    assert repl._prompt() == repl.PROMPT
    assert repl._continuation_prompt() == repl.CONTINUATION_PROMPT
    assert len({repl.PROMPT, repl.CONTINUATION_PROMPT, repl.COMMAND_PROMPT}) == 3
    # A continuation must never read as a fresh message prompt.
    assert repl.CONTINUATION_PROMPT.strip() != repl.PROMPT.strip()


def test_continuation_prompt_appears_for_a_continued_message() -> None:
    api = FakeApi(submit=[session(), message("ok"), finished(), done()])
    repl, out, _ = make_repl(
        api,
        lines=["line one \\", "line two", "/quit"],
        interactive=True,
    )

    assert repl.run() == 0
    assert repl.CONTINUATION_PROMPT in out.getvalue()
    assert api.submitted[0]["text"] == "line one\nline two"


def test_slash_input_is_echoed_under_the_command_prompt() -> None:
    api = FakeApi()
    repl, out, _ = make_repl(api, lines=["/help", "/quit"], interactive=True)

    assert repl.run() == 0
    assert f"{repl.COMMAND_PROMPT}/help" in out.getvalue()
    # Still a local command: nothing reached the model.
    assert api.submitted == []


def test_prompts_and_command_echo_stay_out_of_piped_output() -> None:
    api = FakeApi()
    repl, out, _ = make_repl(api, lines=["/help", "/quit"], interactive=False)

    assert repl.run() == 0
    output = out.getvalue()
    assert repl.PROMPT not in output
    assert repl.COMMAND_PROMPT not in output
    assert "/help" in output


# ---------------------------------------------------------------------------
# Interaction prompts
# ---------------------------------------------------------------------------


def _approval_turn() -> list[tuple[dict[str, Any], int | None]]:
    return [
        session(),
        ev(
            {
                "type": "tool_approval_request",
                "request_id": "req-1",
                "session_id": "sess-1",
                "tool": "shell",
                "input": {"command": "rm -rf build"},
                "risk": "high",
                "question": "",
                "choices": [],
                "allow_freeform": False,
                "header": "",
            },
            1,
        ),
        message("done"),
        finished(),
        done(),
    ]


def test_tool_approval_prompt_approves_on_yes() -> None:
    api = FakeApi(submit=_approval_turn())
    repl, out, _ = make_repl(api, lines=["y"])

    assert repl.run_once("please clean") == 0
    assert api.resolved == [
        (
            "req-1",
            {
                "session_id": "sess-1",
                "decision": "approve",
                "remember": False,
                "note": "",
            },
        )
    ]
    assert "tool approval: shell" in out.getvalue()


def test_tool_approval_with_closed_stdin_denies_instead_of_hanging() -> None:
    api = FakeApi(submit=_approval_turn())
    repl, out, _ = make_repl(api, lines=[])

    assert repl.run_once("please clean") == 0
    assert api.resolved[0][1]["decision"] == "deny"
    assert "No input available" in out.getvalue()


def test_tool_approval_denies_on_blank_answer() -> None:
    api = FakeApi(submit=_approval_turn())
    repl, _, _ = make_repl(api, lines=[""])

    repl.run_once("please clean")
    assert api.resolved[0][1]["decision"] == "deny"


def test_question_prompt_returns_the_selected_choice() -> None:
    turn = [
        session(),
        ev(
            {
                "type": "user_question",
                "request_id": "req-2",
                "session_id": "sess-1",
                "header": "Deploy",
                "question": "Which environment?",
                "choices": ["staging", "production"],
                "questions": [
                    {
                        "question": "Which environment?",
                        "choices": [
                            {"label": "staging", "recommended": True},
                            {"label": "production", "recommended": False},
                        ],
                        "allow_free_form": False,
                        "header": "Deploy",
                    }
                ],
            },
            1,
        ),
        message("ok"),
        finished(),
        done(),
    ]
    api = FakeApi(submit=turn)
    repl, _, _ = make_repl(api, lines=["2"])

    repl.run_once("deploy it")
    assert api.resolved[0][1]["answers"] == [
        {"answer": "production", "choice": "production"}
    ]


def test_json_mode_never_prompts_and_denies_approvals() -> None:
    api = FakeApi(submit=_approval_turn())
    repl, out, _ = make_repl(api, lines=["y"], json_mode=True)

    assert repl.run_once("please clean") == 0
    assert api.resolved[0][1]["decision"] == "deny"

    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert all("seq" in line and "type" in line for line in lines)
    assert any(line["type"] == "tool_approval_request" for line in lines)
    assert "\x1b" not in out.getvalue()


def test_one_shot_reports_a_failed_turn() -> None:
    api = FakeApi(submit=[session(), message("partial"), finished("failed"), done()])
    repl, _, _ = make_repl(api)

    assert repl.run_once("do it") == 1


# ---------------------------------------------------------------------------
# Session continuity
# ---------------------------------------------------------------------------


def test_session_pointer_is_remembered_and_reused(tmp_path: Path) -> None:
    config = CliConfig(host="http://test")
    store = SessionStore(tmp_path / "session.json")
    first = FakeApi()
    first.create_payload = {"id": "session-one"}

    session_id = resolve_session(first, store, config=config)
    assert session_id == "session-one"
    assert store.load("http://test") == "session-one"

    second = FakeApi()
    assert resolve_session(second, store, config=config) == "session-one"
    assert second.get_turn_calls == ["session-one"]
    assert second.created == []

    third = FakeApi()
    third.create_payload = {"id": "session-two"}
    assert resolve_session(third, store, config=config, new=True) == "session-two"
    assert store.load("http://test") == "session-two"


def test_session_pointer_for_another_host_is_ignored(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "session.json")
    store.save("old-session", "http://old-host")

    assert store.load("http://new-host") is None


def test_bare_chat_creates_a_session_instead_of_adopting_a_server_one(
    tmp_path: Path,
) -> None:
    """No pointer means NEW. A server session is never adopted implicitly.

    This is the data-safety rung: another client (the web UI, another machine)
    can have sessions on the server, and a bare invocation must not drop the
    user into one of them without saying so.
    """
    api = FakeApi()
    api.list_payload = {"items": [{"id": "someone-elses-session"}]}
    api.create_payload = {"id": "fresh-session"}
    store = SessionStore(tmp_path / "session.json")

    session_id = resolve_session(api, store, config=CliConfig(host="http://test"))

    assert session_id == "fresh-session"
    assert session_id != "someone-elses-session"
    assert api.created == [{"model": None, "agent_id": None}]
    # No listing at all: the adoption path does not exist to be reached.
    assert api.list_calls == []
    assert store.load("http://test") == "fresh-session"


def test_stored_pointer_resumes_without_listing_server_sessions(
    tmp_path: Path,
) -> None:
    api = FakeApi()
    api.list_payload = {"items": [{"id": "newest-session"}]}
    store = SessionStore(tmp_path / "session.json")
    store.save("mine", "http://test")

    session_id = resolve_session(api, store, config=CliConfig(host="http://test"))

    assert session_id == "mine"
    assert api.created == []
    assert api.list_calls == []


def test_explicit_session_id_wins_over_the_stored_pointer(tmp_path: Path) -> None:
    api = FakeApi()
    store = SessionStore(tmp_path / "session.json")
    store.save("pointer-session", "http://test")

    session_id = resolve_session(
        api,
        store,
        config=CliConfig(host="http://test"),
        requested_session="asked-session",
    )

    assert session_id == "asked-session"
    assert api.get_turn_calls == ["asked-session"]
    assert api.created == []
    # The pointer follows the session actually in use.
    assert store.load("http://test") == "asked-session"


def test_last_flag_explicitly_resumes_the_newest_server_session(tmp_path: Path) -> None:
    api = FakeApi()
    api.list_payload = {"items": [{"id": "recent-session", "title": "Yesterday"}]}
    store = SessionStore(tmp_path / "session.json")

    resolution = resolve_session(
        api, store, config=CliConfig(host="http://test"), last=True
    )

    assert resolution == "recent-session"
    assert resolution.created is False
    assert resolution.title == "Yesterday"
    assert api.created == []
    assert api.list_calls == [{"kind": "chat", "limit": 1}]
    assert store.load("http://test") == "recent-session"


def test_explicit_missing_session_is_an_error(tmp_path: Path) -> None:
    api = FakeApi()
    api.missing.add("nope")
    store = SessionStore(tmp_path / "session.json")

    from lucent.cli.errors import CliError

    with pytest.raises(CliError):
        resolve_session(
            api,
            store,
            config=CliConfig(host="http://test"),
            requested_session="nope",
        )


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def test_add_parser_exposes_chat_flags() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    add_parser(subparsers)

    args = parser.parse_args(
        ["chat", "hello", "world", "--new", "--model", "m1", "--agent", "a1", "--no-color"]
    )
    assert args.command == "chat"
    assert args.message == ["hello", "world"]
    assert args.new is True
    assert args.model == "m1"
    assert args.agent == "a1"
    assert args.no_color is True


def test_add_parser_rejects_new_and_session_together() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    add_parser(subparsers)

    with pytest.raises(SystemExit):
        parser.parse_args(["chat", "--new", "--session", "abc"])


# ---------------------------------------------------------------------------
# Input layer
# ---------------------------------------------------------------------------
#
# The prompt_toolkit session is only opened when a real terminal is present and
# nobody supplied an input function, so these tests take one of three routes:
# assert the readline path stayed in use, simulate the missing dependency, or
# inject a recording session in place of the real one. The last of those is
# what pins the REPL side of the contract — prompt states, toolbar updates and
# history — without a terminal.


class RecordingInputSession:
    """A stand-in for ``lucent.cli.prompt.InteractiveSession``."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.states: list[Any] = []
        self.statuses: list[dict[str, Any]] = []
        self.saved = 0

    def read(self, state: Any) -> str:
        self.states.append(state)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)

    def set_status(self, **fields: Any) -> None:
        self.statuses.append(fields)

    def save_history(self) -> None:
        self.saved += 1


def make_bare_repl(
    api: FakeApi,
    *,
    banner: BannerInfo | None = None,
    completion_sources: dict[str, tuple[str, ...]] | None = None,
    candidate_loader: Any = None,
) -> tuple[Repl, io.StringIO]:
    """A Repl with no ``input_fn``, so it is allowed to open a prompt session."""
    out = io.StringIO()
    renderer = Renderer(out, color=False, width=0, interactive=True)
    repl = Repl(
        api=api,
        session_id="sess-1",
        renderer=renderer,
        out=out,
        err=io.StringIO(),
        interactive=True,
        enable_history=False,
        banner=banner,
        completion_sources=completion_sources,
        candidate_loader=candidate_loader,
    )
    return repl, out


def test_repl_drives_the_prompt_session_and_updates_the_toolbar(monkeypatch) -> None:
    import lucent.cli.prompt as prompt_module

    api = FakeApi()
    recording = RecordingInputSession(["/model m2", "/agent reviewer", "hello", "/quit"])
    captured: dict[str, Any] = {}

    def build(**kwargs: Any) -> RecordingInputSession:
        captured.update(kwargs)
        return recording

    monkeypatch.setattr(prompt_module, "build_session", build)
    repl, out = make_bare_repl(
        api, completion_sources={"agents": ("reviewer",), "sessions": ("s1",)}
    )

    assert repl.run() == 0
    assert repl._input_session is recording

    # The caller's completion lists reach the prompt, and history stays on the
    # configured file (here disabled, hence None).
    assert captured["agents"] == ("reviewer",)
    assert captured["sessions"] == ("s1",)
    assert captured["history_path"] is None

    # prompt_toolkit paints the prompt; the REPL must not print it as well.
    assert [state.prompt for state in recording.states] == [Repl.PROMPT] * 4
    assert Repl.PROMPT not in out.getvalue()

    # A switch is visible in the toolbar immediately, before the next prompt.
    assert {"agent": None, "model": "m2", "session_id": "sess-1"} in recording.statuses
    assert {
        "agent": "reviewer",
        "model": "m2",
        "session_id": "sess-1",
    } in recording.statuses
    assert recording.saved == 1


def test_prompt_session_receives_the_continuation_state(monkeypatch) -> None:
    import lucent.cli.prompt as prompt_module

    api = FakeApi(submit=[session(), message("ok"), finished(), done()])
    recording = RecordingInputSession(["line one \\", "line two", "/quit"])
    monkeypatch.setattr(prompt_module, "build_session", lambda **kw: recording)
    repl, _ = make_bare_repl(api)

    assert repl.run() == 0
    assert [state.prompt for state in recording.states] == [
        Repl.PROMPT,
        Repl.CONTINUATION_PROMPT,
        Repl.PROMPT,
    ]
    assert [state.continuation for state in recording.states] == [False, True, False]
    assert api.submitted[0]["text"] == "line one\nline two"


def test_banner_still_print_before_the_first_prompt_session_read(monkeypatch) -> None:
    import lucent.cli.prompt as prompt_module

    api = FakeApi()
    recording = RecordingInputSession(["/quit"])
    monkeypatch.setattr(prompt_module, "build_session", lambda **kw: recording)
    banner = BannerInfo(
        version="0.4.0",
        host="http://localhost:8000",
        identity="signed in as tester",
        agent="reviewer",
        model="claude-x",
        session_id="0123456789abcdef",
    )
    repl, out = make_bare_repl(api, banner=banner)

    assert repl.run() == 0
    output = out.getvalue()
    assert "Lucent 0.4.0 · http://localhost:8000" in output
    assert "agent reviewer · model claude-x" in output
    assert "session RESUMED 01234567" in output
    assert recording.states  # the prompt session was actually driven


def test_repl_falls_back_to_readline_when_prompt_toolkit_is_missing(monkeypatch) -> None:
    # ``None`` in sys.modules makes ``import lucent.cli.prompt`` raise
    # ImportError, which is exactly what a host without prompt_toolkit sees.
    monkeypatch.setitem(sys.modules, "lucent.cli.prompt", None)
    answered: list[str] = ["/quit"]

    def fake_input() -> str:
        if not answered:
            raise EOFError
        return answered.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    api = FakeApi()
    repl, out = make_bare_repl(api)

    assert repl.run() == 0
    assert repl._input_session is None
    # The readline path echoed the command under the command prompt.
    assert f"{repl.COMMAND_PROMPT}/quit" in out.getvalue()


def test_json_mode_never_opens_a_prompt_session() -> None:
    # A TTY is not enough: --json is one JSON object per line and no escapes.
    api = FakeApi(submit=[session(), message("hi"), finished(), done()])
    out = io.StringIO()
    renderer = Renderer(out, color=True, width=80, interactive=True)
    repl = Repl(
        api=api,
        session_id="sess-1",
        renderer=renderer,
        out=out,
        err=io.StringIO(),
        input_fn=Lines(["hello", "/quit"]),
        interactive=True,
        json_mode=True,
        enable_history=False,
    )

    assert repl.run() == 0
    assert repl._input_session is None
    assert "\x1b" not in out.getvalue()


def test_json_output_is_one_object_per_line_with_no_ansi_bytes() -> None:
    api = FakeApi(
        submit=[
            session(),
            text("streamed", 1),
            ev({"type": "tool_call", "tool": "shell", "input": "ls"}, 2),
            ev({"type": "tool_result", "tool": "shell", "output": "ok"}, 3),
            message("streamed answer"),
            finished(),
            done(),
        ]
    )
    out = io.StringIO()
    renderer = Renderer(out, color=True, width=80, interactive=True)
    repl = Repl(
        api=api,
        session_id="sess-1",
        renderer=renderer,
        out=out,
        err=io.StringIO(),
        input_fn=Lines(["hello", "/quit"]),
        interactive=True,
        json_mode=True,
        enable_history=False,
    )

    assert repl.run() == 0
    assert "\x1b" not in out.getvalue()
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [event["type"] for event in events][:1] == ["session"]
    assert "text_delta" in [event["type"] for event in events]
    assert all("seq" in event for event in events)


def test_programmatic_input_fn_keeps_the_readline_path() -> None:
    # Tests and embedded callers own input; nothing may open a terminal on
    # their behalf, even with interactive=True.
    api = FakeApi()
    repl, out, _ = make_repl(api, lines=["/help", "/quit"], interactive=True)

    assert repl.run() == 0
    assert repl._input_session is None
    assert f"{repl.COMMAND_PROMPT}/help" in out.getvalue()


# ---------------------------------------------------------------------------
# Pickers
# ---------------------------------------------------------------------------
#
# A bare /agent, /model or /session asks the prompt layer for an inline menu.
# The prompt_toolkit rendering itself is proven through a pty in
# tests/test_cli_pickers.py; here the REPL side is pinned — which list it
# loads, what a selection changes, and that a failed or empty fetch costs one
# line instead of the loop.


class PickingInputSession(RecordingInputSession):
    """A recording prompt session that answers pickers with canned choices."""

    def __init__(self, lines: list[str], *, choices: list[str | None]) -> None:
        super().__init__(lines)
        self.choices = list(choices)
        self.picks: list[str] = []
        self.offered: list[list[tuple[str, str]]] = []

    def pick(self, command: str, candidates: Any, *, message: str = "") -> str | None:
        self.picks.append(command)
        self.offered.append([(c.value, c.label) for c in candidates])
        if not self.choices:
            raise EOFError
        return self.choices.pop(0)


def picking_repl(
    monkeypatch,
    api: FakeApi,
    *,
    lines: list[str],
    choices: list[str | None],
    loader: Any,
) -> tuple[Repl, io.StringIO, PickingInputSession, list[str]]:
    import lucent.cli.prompt as prompt_module

    recording = PickingInputSession(lines, choices=choices)
    monkeypatch.setattr(prompt_module, "build_session", lambda **kw: recording)
    calls: list[str] = []

    def candidate_loader(kind: str) -> list[tuple[str, str]]:
        calls.append(kind)
        return loader(kind)

    repl, out = make_bare_repl(api, candidate_loader=candidate_loader)
    return repl, out, recording, calls


def test_bare_agent_opens_a_picker_and_updates_agent_and_toolbar(monkeypatch) -> None:
    api = FakeApi()
    repl, out, recording, calls = picking_repl(
        monkeypatch,
        api,
        lines=["/agent", "/quit"],
        choices=["code"],
        loader=lambda kind: [("code", "code"), ("reviewer", "reviewer")],
    )

    assert repl.run() == 0
    assert repl.agent == "code"
    assert recording.picks == ["/agent"]
    assert recording.offered == [[("code", "code"), ("reviewer", "reviewer")]]
    assert calls == ["agents"]
    assert "agent -> code" in out.getvalue()
    # The toolbar is repainted before the next prompt.
    assert {
        "agent": "code",
        "model": None,
        "session_id": "sess-1",
    } in recording.statuses


def test_bare_model_picker_reports_model_arrow(monkeypatch) -> None:
    api = FakeApi()
    repl, out, recording, calls = picking_repl(
        monkeypatch,
        api,
        lines=["/model", "/quit"],
        choices=["deepseek-v4.1-flash:cloud"],
        loader=lambda kind: [("deepseek-v4.1-flash:cloud", "deepseek-v4.1-flash:cloud")],
    )

    assert repl.run() == 0
    assert repl.model == "deepseek-v4.1-flash:cloud"
    assert calls == ["models"]
    assert "model -> deepseek-v4.1-flash:cloud" in out.getvalue()
    assert {
        "agent": None,
        "model": "deepseek-v4.1-flash:cloud",
        "session_id": "sess-1",
    } in recording.statuses


def test_bare_session_picker_switches_and_says_resumed(tmp_path, monkeypatch) -> None:
    api = FakeApi()
    session_id = "3f2a1c9d-0000-4000-8000-000000000000"
    repl, out, recording, calls = picking_repl(
        monkeypatch,
        api,
        lines=["/session", "/quit"],
        choices=[session_id],
        loader=lambda kind: [(session_id, "3f2a1c9d  Yesterday")],
    )

    assert repl.run() == 0
    assert repl.session_id == session_id
    assert calls == ["sessions"]
    assert "session -> 3f2a1c9d (resumed)" in out.getvalue()
    assert {
        "agent": None,
        "model": None,
        "session_id": session_id,
    } in recording.statuses


def test_picker_escape_cancels_without_changing_anything(monkeypatch) -> None:
    api = FakeApi()
    repl, out, recording, _ = picking_repl(
        monkeypatch,
        api,
        lines=["/agent", "/quit"],
        choices=[None],
        loader=lambda kind: [("code", "code")],
    )

    assert repl.run() == 0
    assert repl.agent is None
    assert "cancelled." in out.getvalue()


def test_picker_lists_are_loaded_once_and_cached(monkeypatch) -> None:
    api = FakeApi()
    repl, _, recording, calls = picking_repl(
        monkeypatch,
        api,
        lines=["/agent", "/agent", "/quit"],
        choices=["code", "reviewer"],
        loader=lambda kind: [("code", "code"), ("reviewer", "reviewer")],
    )

    assert repl.run() == 0
    assert calls == ["agents"]
    assert recording.picks == ["/agent", "/agent"]
    assert repl.agent == "reviewer"


def test_picker_fetch_failure_is_one_line_and_the_loop_stays_usable(monkeypatch) -> None:
    from lucent.cli.errors import CliError

    api = FakeApi()

    def loader(kind: str) -> list[tuple[str, str]]:
        raise CliError("Permission denied (HTTP 403).")

    repl, out, recording, _ = picking_repl(
        monkeypatch,
        api,
        lines=["/agent", "/model m2", "/quit"],
        choices=[],
        loader=loader,
    )

    assert repl.run() == 0
    output = out.getvalue()
    assert "could not list agents: Permission denied (HTTP 403)." in output
    # No menu was opened on a failed fetch...
    assert recording.picks == []
    # ...and the next line still reached the ordinary command path.
    assert "model: m2" in output


def test_empty_picker_list_says_so_and_does_not_open_a_menu(monkeypatch) -> None:
    api = FakeApi()
    repl, out, recording, _ = picking_repl(
        monkeypatch,
        api,
        lines=["/agent", "/quit"],
        choices=[],
        loader=lambda kind: [],
    )

    assert repl.run() == 0
    assert "no agents available" in out.getvalue()
    assert recording.picks == []


def test_picker_without_a_loader_uses_the_startup_completion_sources(monkeypatch) -> None:
    import lucent.cli.prompt as prompt_module

    api = FakeApi()
    recording = PickingInputSession(["/agent", "/quit"], choices=["reviewer"])
    monkeypatch.setattr(prompt_module, "build_session", lambda **kw: recording)
    repl, out = make_bare_repl(api, completion_sources={"agents": ("reviewer",)})

    assert repl.run() == 0
    assert repl.agent == "reviewer"
    assert "agent -> reviewer" in out.getvalue()
