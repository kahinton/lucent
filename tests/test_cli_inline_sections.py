"""Unit tests for the inline Ctrl-S section switcher.

Ctrl-S opens a chooser above the prompt; picking one draws that section in
place, and leaving it returns to the prompt without ever touching the
alternate screen. These tests pin the decisions without a terminal:

* the chooser's open/pick/cancel contract and the Ctrl-S binding;
* every section rendering through its **real** pane class over a mocked
  transport, so the switcher cannot grow a second renderer;
* the footer switching to the capture hint while a section owns the keyboard,
  and the pane-first key rule keeping ``q`` a typed character there;
* the refusal for ``--json`` and for a pipe, before prompt_toolkit is touched;
* ``/browse`` delegating to the inline switcher, not the full-screen app.

The real terminal — scrollback preserved, no alternate screen, a section key
handled — is covered in ``test_cli_inline_sections_pty.py``.
"""

from __future__ import annotations

import io
import json
from typing import Any

import httpx

from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.panes.activity import ActivityPane
from lucent.cli.panes.definitions import DefinitionsPane
from lucent.cli.panes.handoffs import HandoffsPane
from lucent.cli.panes.memories import MemoriesPane
from lucent.cli.panes.requests import RequestsPane
from lucent.cli.prompt import (
    CHOOSER_HINT,
    SECTION_REQUEST,
    InlineSections,
    InteractiveSession,
    PromptState,
    Status,
    build_key_bindings,
    build_section_entries,
    build_sections_application,
    run_sections,
)
from lucent.cli.render import Renderer
from lucent.cli.repl import Repl

API_KEY = "sk-live-never-render-me"
STAMP = "2026-12-17T20:00:00+00:00"


# ---------------------------------------------------------------------------
# A fake server with one recognisable marker per section
# ---------------------------------------------------------------------------


def _payloads() -> dict[str, Any]:
    """One realistic response per endpoint the five panes read."""
    return {
        # Activity: the event fold and the background summary it shares with
        # the toolbar.
        "/api/requests/events": [
            {
                "event_type": "claimed",
                "task_id": "task-1",
                "task_title": "ActivityMarkerTask",
                "request_title": "activity row",
                "created_at": STAMP,
            }
        ],
        "/api/schedules/summary": {
            "total": 0,
            "active": 0,
            "paused": 0,
            "completed": 0,
            "due_now": 0,
        },
        "/api/requests/queue": {
            "items": [],
            "total_count": 0,
            "offset": 0,
            "limit": 100,
            "has_more": False,
        },
        "/api/requests/queue/pending": {"total_count": 0},
        "/api/schedules": {"items": [], "total_count": 0, "has_more": False},
        # Requests.
        "/api/requests": {
            "items": [
                {
                    "id": "req-1",
                    "title": "RequestsMarkerTitle",
                    "status": "running",
                    "created_at": STAMP,
                    "updated_at": STAMP,
                }
            ],
            "total_count": 1,
            "offset": 0,
            "limit": 200,
            "has_more": False,
        },
        # Memories.
        "/api/search": {
            "memories": [
                {
                    "id": "mem-1",
                    "type": "experience",
                    "importance": 5,
                    "content": "MemoriesMarkerContent",
                    "tags": [],
                    "created_at": STAMP,
                }
            ],
            "total_count": 1,
            "offset": 0,
            "limit": 200,
            "has_more": False,
        },
        # Handoffs: the same page shape Activity's total reads.
        "/api/handoffs": {
            "items": [
                {
                    "id": "h-1",
                    "title": "HandoffsMarkerTitle",
                    "status": "open",
                    "source": "daemon",
                    "created_at": STAMP,
                    "updated_at": STAMP,
                    "needs_response": False,
                    "interaction_type": "message",
                }
            ],
            "total_count": 1,
            "offset": 0,
            "limit": 1,
            "has_more": False,
        },
        "/api/handoffs/attention-count": {"count": 1},
        # Definitions.
        "/api/definitions/proposals": {
            "total": 1,
            "agents": [],
            "skills": [
                {
                    "id": "prop-1",
                    "name": "definitions-marker-skill",
                    "description": "A proposal.",
                    "proposal_reason": "A measurable problem.",
                    "status": "pending",
                    "created_at": STAMP,
                }
            ],
            "hooks": [],
            "mcp_servers": [],
            "managed_tools": [],
        },
    }


def _client(payloads: dict[str, Any] | None = None) -> ApiClient:
    data = _payloads() if payloads is None else payloads

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path not in data:
            return httpx.Response(404, json={"error": f"no fake for {path}"})
        return httpx.Response(200, json=data[path])

    return ApiClient(
        CliConfig(host="http://lucent.test", api_key=API_KEY),
        transport=httpx.MockTransport(handler),
        retries=0,
    )


def _panes() -> list[Any]:
    """The real registry order, each pane over the same mocked client."""
    client = _client()
    return [
        ActivityPane(client=client),
        RequestsPane(client=client),
        MemoriesPane(client=client),
        HandoffsPane(client=client),
        DefinitionsPane(client=client),
    ]


def _entries() -> tuple[Any, ...]:
    return build_section_entries(_panes())


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:  # noqa: D401 - a stream predicate
        return True


# ---------------------------------------------------------------------------
# Chooser: one key, open / pick / cancel
# ---------------------------------------------------------------------------


def test_ctrl_s_is_bound_and_tab_is_left_to_completion() -> None:
    from prompt_toolkit.keys import Keys

    keys = {binding.keys for binding in build_key_bindings().bindings}
    assert (Keys.ControlS,) in keys, "Ctrl-S is the one-keystroke switcher"
    assert (Keys.ControlI,) not in keys, "Tab belongs to completion"


def test_the_chooser_lists_the_five_sections_and_picks_with_enter() -> None:
    entries = _entries()
    assert [entry.title for entry in entries] == [
        "Activity",
        "Requests",
        "Memories",
        "Handoffs",
        "Definitions",
    ]

    viewer = InlineSections(entries)
    assert viewer.mode == "choosing"
    assert viewer.footer(200) == CHOOSER_HINT

    assert viewer.handle_key("down") is False
    assert viewer.handle_key("down") is False
    assert viewer.chooser.selected().title == "Memories"

    # Enter opens, and does not also close: the section now owns the view.
    assert viewer.handle_key("enter") is False
    assert viewer.mode == "section"
    assert viewer.entry is not None
    assert viewer.entry.title == "Memories"
    assert "MemoriesMarkerContent" in "\n".join(viewer.body(120, 30))
    assert viewer.footer(200) != CHOOSER_HINT


def test_escape_cancels_the_chooser_without_opening_a_section() -> None:
    viewer = InlineSections(_entries())
    assert viewer.handle_key("escape") is True
    assert viewer.view is None
    assert viewer.mode == "choosing"


def test_the_chooser_application_picks_and_closes_through_its_bindings() -> None:
    """The real prompt_toolkit dispatcher, driven by a pipe."""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    viewer = InlineSections(_entries())
    with create_pipe_input() as pipe_input:
        app = build_sections_application(viewer, input=pipe_input, output=DummyOutput())
        pipe_input.send_text("\r")
        pipe_input.send_text("q")
        app.run()

    assert viewer.mode == "section"
    assert viewer.entry is not None
    assert viewer.entry.title == "Activity"


# ---------------------------------------------------------------------------
# Every section through its real pane
# ---------------------------------------------------------------------------


def test_each_section_renders_and_reports_status_through_its_real_pane() -> None:
    entries = _entries()
    assert [type(entry.pane) for entry in entries] == [
        ActivityPane,
        RequestsPane,
        MemoriesPane,
        HandoffsPane,
        DefinitionsPane,
    ]
    markers = {
        "Activity": "ActivityMarkerTask",
        "Requests": "RequestsMarkerTitle",
        "Memories": "MemoriesMarkerContent",
        "Handoffs": "HandoffsMarkerTitle",
        "Definitions": "definitions-marker-skill",
    }

    for index, entry in enumerate(entries):
        viewer = InlineSections(entries)
        viewer.chooser.index = index
        assert viewer.handle_key("enter") is False

        text = "\n".join(viewer.body(140, 30))
        assert markers[entry.title] in text, (entry.title, text)
        assert "\x1b" not in text, "a section body is plain terminal text"

        footer = viewer.footer(200)
        assert "updated" in footer
        assert footer.startswith(entry.pane.status().split(" · ")[0])


# ---------------------------------------------------------------------------
# Capture hint and pane-first keys
# ---------------------------------------------------------------------------


def test_the_footer_switches_to_the_capture_hint_while_the_section_types() -> None:
    entries = _entries()
    memory_index = [entry.title for entry in entries].index("Memories")
    viewer = InlineSections(entries)
    viewer.chooser.index = memory_index
    viewer.handle_key("enter")

    assert "INSERT" not in viewer.footer(200), "search starts in navigate mode"

    # "/" puts the Memories query line in charge. The footer must stop
    # advertising a q that would only be typed.
    assert viewer.handle_key("/") is False
    assert viewer.capturing is True
    footer = viewer.footer(200)
    assert "INSERT" in footer
    assert "q quit" not in footer

    # q is a character now, not an exit.
    assert viewer.handle_key("q") is False
    assert "INSERT" in viewer.footer(200)

    # The first Escape only blurs the query; the section stays open.
    assert viewer.handle_key("escape") is False
    assert viewer.capturing is False
    assert "INSERT" not in viewer.footer(200)

    # The second Escape is declined by the pane and closes the section.
    assert viewer.handle_key("escape") is True


def test_a_section_key_is_dispatched_to_the_pane_before_the_container() -> None:
    entries = _entries()
    request_index = [entry.title for entry in entries].index("Requests")
    viewer = InlineSections(entries)
    viewer.chooser.index = request_index
    viewer.handle_key("enter")

    pane = viewer.entry.pane
    assert pane.handle_key("j") is True, "the list owns j"
    assert viewer.handle_key("j") is False, "a consumed j does not close the view"
    assert pane.status().startswith("1 of 1")


# ---------------------------------------------------------------------------
# Refusals: --json and a pipe, before any terminal library is touched
# ---------------------------------------------------------------------------


def test_the_switcher_refuses_json_and_a_pipe_without_writing_escapes() -> None:
    json_err = io.StringIO()
    assert (
        run_sections(
            json_mode=True,
            stdin=FakeTTY(),
            stdout=FakeTTY(),
            stderr=json_err,
        )
        == 2
    )
    assert "--json" in json_err.getvalue()

    pipe_err = io.StringIO()
    assert (
        run_sections(
            stdin=io.StringIO(),
            stdout=io.StringIO(),
            stderr=pipe_err,
        )
        == 2
    )
    assert "interactive terminal" in pipe_err.getvalue()

    combined = json_err.getvalue() + pipe_err.getvalue()
    assert "\x1b" not in combined
    assert combined.count("\n") == 2, "one clear line per refusal"


# ---------------------------------------------------------------------------
# Prompt wiring and /browse
# ---------------------------------------------------------------------------


class FakePromptSession:
    """The part of ``PromptSession`` the read loop uses."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.messages: list[Any] = []
        self.input = object()
        self.output = object()

    def prompt(self, message: Any = "") -> str:
        self.messages.append(message)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


def test_read_draws_the_switcher_and_prompts_again() -> None:
    session = FakePromptSession([SECTION_REQUEST, "hello"])
    interactive = InteractiveSession(session, status=Status(), history_path=None)
    opened: list[bool] = []
    interactive.open_sections = lambda: opened.append(True) or 0  # type: ignore[method-assign]

    assert interactive.read(PromptState(prompt="lucent> ")) == "hello"
    assert opened == [True]
    # The prompt is re-opened with the same label after the switcher closes.
    # The message is the live callable that carries the chrome above the
    # label, so the label is its final fragment.
    assert len(session.messages) == 2
    for message in session.messages:
        assert callable(message)
        assert message()[-1] == ("class:prompt", "lucent> ")


class SessionWithSections:
    """A prompt session double carrying the inline switcher."""

    def __init__(self) -> None:
        self.opened = 0

    def open_sections(self) -> int:
        self.opened += 1
        return 0


def _repl(*, json_mode: bool = False) -> tuple[Repl, io.StringIO, io.StringIO]:
    class SilentApi:
        def submit_turn(self, **kwargs: Any):
            return iter(())

        def cancel_turn(self, turn_id: str) -> None:
            pass

    out = io.StringIO()
    err = io.StringIO()
    repl = Repl(
        api=SilentApi(),
        session_id="sess-1",
        renderer=Renderer(out, color=False, width=0, interactive=json_mode),
        out=out,
        err=err,
        input_fn=lambda: "",
        interactive=True,
        json_mode=json_mode,
        enable_history=False,
    )
    return repl, out, err


def test_slash_browse_opens_the_inline_switcher() -> None:
    repl, out, _ = _repl()
    session = SessionWithSections()
    repl._input_session = session

    assert repl._slash_command("/browse") is None
    assert session.opened == 1
    assert "Unknown command" not in out.getvalue()


def test_slash_browse_refuses_off_a_terminal_and_under_json() -> None:
    pipe_repl, pipe_out, _ = _repl()
    assert pipe_repl._input_session is None
    pipe_repl._slash_command("/browse")
    assert "/browse needs an interactive terminal" in pipe_out.getvalue()

    json_repl, json_out, _ = _repl(json_mode=True)
    json_repl._input_session = SessionWithSections()
    json_repl._slash_command("/browse")
    event = json.loads(json_out.getvalue().splitlines()[-1])
    assert event["type"] == "client_notice"
    assert "interactive terminal" in event["message"]
