"""Tests for the Handoffs pane in ``lucent-cli browse``.

The HTTP layer is mocked at the transport boundary, so the pane runs through
the real :class:`~lucent.cli.client.ApiClient` and the real handoff helpers it
reuses. A fixed wall clock makes every age deterministic.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.panes import Pane, build_panes
from lucent.cli.panes.handoffs import (
    FILTER_ORDER,
    REFRESH_SECONDS,
    HandoffsPane,
)

API_KEY = "sk-live-never-render-me"
HANDOFFS = "/api/handoffs"

#: Every age assertion is relative to this instant.
NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class Api:
    """A mutable fake server: list page, per-handoff details, and failures."""

    def __init__(self) -> None:
        self.list_payload: dict[str, Any] = {
            "items": [],
            "total_count": 0,
            "offset": 0,
            "limit": 100,
            "has_more": False,
        }
        self.details: dict[str, dict[str, Any]] = {}
        self.list_status = 200
        self.detail_status = 200
        self.requests: list[httpx.Request] = []

    @property
    def count(self) -> int:
        return len(self.requests)

    def last_params(self) -> dict[str, str]:
        return dict(self.requests[-1].url.params)

    def client(self) -> ApiClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            path = request.url.path
            if path == HANDOFFS:
                if self.list_status >= 400:
                    return httpx.Response(
                        self.list_status, json={"detail": "list exploded"}
                    )
                return httpx.Response(200, json=self.list_payload)
            if path.startswith(HANDOFFS + "/"):
                handoff_id = path[len(HANDOFFS) + 1 :]
                if self.detail_status >= 400:
                    return httpx.Response(
                        self.detail_status, json={"detail": "detail exploded"}
                    )
                payload = self.details.get(handoff_id)
                if payload is None:
                    return httpx.Response(404, json={"detail": "no such handoff"})
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={"detail": f"no fake for {path}"})

        return ApiClient(
            CliConfig(host="http://lucent.test", api_key=API_KEY),
            transport=httpx.MockTransport(handler),
            retries=0,
        )


def _row(
    handoff_id: str,
    title: str,
    *,
    status: str = "open",
    source: str = "daemon",
    created_at: str = "2026-12-16T11:00:00+00:00",
    needs_response: bool = False,
    interaction_type: str = "message",
) -> dict[str, Any]:
    """One ``GET /api/handoffs`` row, with the fields the pane reads."""
    return {
        "id": handoff_id,
        "title": title,
        "status": status,
        "source": source,
        "interaction_type": interaction_type,
        "created_at": created_at,
        "updated_at": created_at,
        "requires_response": needs_response,
        "needs_response": needs_response,
        "message_count": 1,
        "reference_count": 0,
    }


def _detail(
    handoff_id: str,
    title: str,
    *,
    status: str = "waiting_on_user",
    requires_response: bool = True,
    response_prompt: str | None = None,
    references: list[dict[str, Any]] | None = None,
    messages: list[dict[str, Any]] | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    thread = messages if messages is not None else []
    refs = references if references is not None else []
    return {
        "id": handoff_id,
        "title": title,
        "status": status,
        "interaction_type": "decision",
        "source": "daemon",
        "created_at": "2026-12-16T11:00:00+00:00",
        "updated_at": "2026-12-16T11:30:00+00:00",
        "resolved_at": None,
        "requires_response": requires_response,
        "response_prompt": response_prompt,
        "body": body,
        "references": refs,
        "messages": thread,
        "message_count": len(thread),
        "reference_count": len(refs),
    }


def _pane(api: Api) -> HandoffsPane:
    return HandoffsPane(client=api.client(), now=lambda: NOW)


def _text(pane: HandoffsPane, width: int = 120) -> str:
    return "\n".join(pane.render(width))


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_pane_declares_the_protocol_and_a_fifteen_second_refresh() -> None:
    pane = HandoffsPane(client=Api().client())
    assert isinstance(pane, Pane)
    assert pane.key == "handoffs"
    assert pane.title == "Handoffs"
    assert pane.refresh_seconds == REFRESH_SECONDS == 15.0


def test_registry_offers_the_handoffs_pane_after_the_existing_panes() -> None:
    panes = build_panes()
    keys = [pane.key for pane in panes]
    assert "handoffs" in keys
    assert keys.index("handoffs") > keys.index("requests"), "appended, not inserted"
    assert keys[-2:] == ["handoffs", "definitions"], "handoffs precedes definitions"


# ---------------------------------------------------------------------------
# List level
# ---------------------------------------------------------------------------


def test_list_rows_show_title_status_age_source_and_needs_response() -> None:
    api = Api()
    api.list_payload = {
        "items": [
            _row(
                "h-1",
                "Cap requires-python below 3.15?",
                status="waiting_on_user",
                source="daemon",
                created_at="2026-12-16T09:53:00+00:00",
                needs_response=True,
            )
        ],
        "total_count": 1,
        "offset": 0,
        "limit": 100,
        "has_more": False,
    }
    pane = _pane(api)
    pane.load()
    lines = pane.render(120)
    text = "\n".join(lines)

    assert "Cap requires-python below 3.15?" in text
    assert "waiting_on_user" in text
    assert "2h 07m" in text, "age is computed from created_at"
    assert "daemon" in text
    assert "needs response" in text
    assert any(line.startswith("> ") for line in lines), "the cursor is visible"
    assert "filter: open" in text


def test_a_row_that_needs_no_response_carries_no_flag() -> None:
    api = Api()
    api.list_payload["items"] = [
        _row("h-1", "For your awareness", status="open", needs_response=False)
    ]
    api.list_payload["total_count"] = 1
    pane = _pane(api)
    pane.load()
    text = _text(pane)

    assert "For your awareness" in text
    assert "needs response" not in text


def test_filter_key_cycles_open_and_all_with_the_documented_params() -> None:
    api = Api()
    api.list_payload["items"] = [_row("h-1", "A question")]
    api.list_payload["total_count"] = 1
    pane = _pane(api)
    pane.load()

    assert FILTER_ORDER == ("open", "all")
    assert "include_resolved" not in api.last_params()

    assert pane.handle_key("f") is True
    assert api.last_params()["include_resolved"] == "true"
    assert "filter: all" in _text(pane)

    assert pane.handle_key("f") is True
    assert "include_resolved" not in api.last_params()
    assert "filter: open" in _text(pane)


def test_empty_list_names_the_active_filter() -> None:
    api = Api()
    pane = _pane(api)
    pane.load()
    assert "No open handoffs." in _text(pane)

    pane.handle_key("f")
    assert "No handoffs to show." in _text(pane)


def test_list_failure_is_inline_and_the_next_refresh_recovers() -> None:
    api = Api()
    api.list_status = 500
    pane = _pane(api)
    pane.load()
    text = _text(pane)
    assert "handoffs unavailable" in text
    assert "list exploded" in text
    assert pane.status().startswith("error")

    api.list_status = 200
    api.list_payload["items"] = [_row("h-1", "Back online")]
    api.list_payload["total_count"] = 1
    pane.load()
    text = _text(pane)
    assert "Back online" in text
    assert "unavailable" not in text


def test_the_cursor_stays_on_the_same_handoff_across_a_refresh() -> None:
    api = Api()
    api.list_payload["items"] = [
        _row("h-1", "First"),
        _row("h-2", "Second"),
    ]
    api.list_payload["total_count"] = 2
    pane = _pane(api)
    pane.load()
    pane.handle_key("j")
    assert pane._selected_id() == "h-2"

    api.list_payload["items"] = list(reversed(api.list_payload["items"]))
    pane.load()
    assert pane._selected_id() == "h-2"


# ---------------------------------------------------------------------------
# Detail level
# ---------------------------------------------------------------------------


def test_enter_opens_the_detail_with_references_and_the_full_thread() -> None:
    api = Api()
    api.list_payload["items"] = [_row("h-1", "One decision needed")]
    api.list_payload["total_count"] = 1
    long_body = ("A sentence that has to survive wrapping. " * 40) + "END-OF-THREAD"
    api.details["h-1"] = _detail(
        "h-1",
        "One decision needed",
        response_prompt="Cap at <3.15, leave it open, or cap at <3.14?",
        references=[
            {
                "reference_type": "request",
                "reference_id": "req-1234",
                "label": "GOAL: Ship lucent-cli — M6",
                "url": "/activity/req-1234",
            },
            {
                "reference_type": "workflow",
                "reference_id": "wf-5678",
                "label": "Workflow: Cognitive Planning",
                "url": None,
            },
        ],
        messages=[
            {
                "sender_type": "daemon",
                "created_at": "2026-12-16T11:00:00+00:00",
                "body": long_body,
            },
            {
                "sender_type": "user",
                "created_at": "2026-12-16T11:15:00+00:00",
                "body": "Leave it open for now.",
            },
        ],
    )
    pane = _pane(api)
    pane.load()

    assert pane.handle_key("enter") is True
    assert api.requests[-1].url.path == f"{HANDOFFS}/h-1"

    text = "\n".join(pane.render(100))
    assert "One decision needed" in text
    assert "references (2)" in text
    assert "GOAL: Ship lucent-cli — M6" in text
    assert "req-1234" in text and "/activity/req-1234" in text
    assert "Workflow: Cognitive Planning" in text
    assert "thread (2 messages)" in text
    assert "[2026-12-16T11:00:00+00:00] daemon" in text
    assert "Leave it open for now." in text
    assert "END-OF-THREAD" in text, "a long message body must not be clipped"
    assert "Cap at <3.15" in text
    assert "detail · waiting_on_user · 2 messages" == pane.status()


def test_a_handoff_with_no_messages_shows_its_body() -> None:
    api = Api()
    api.list_payload["items"] = [_row("h-1", "A note")]
    api.list_payload["total_count"] = 1
    api.details["h-1"] = _detail(
        "h-1", "A note", requires_response=False, messages=[], body="The opening body."
    )
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    text = "\n".join(pane.render(100))

    assert "The opening body." in text
    assert "thread (0 messages)" in text


def test_escape_backs_out_of_detail_and_is_declined_in_the_list() -> None:
    api = Api()
    api.list_payload["items"] = [_row("h-1", "A question")]
    api.list_payload["total_count"] = 1
    api.details["h-1"] = _detail("h-1", "A question")
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")

    assert pane.handle_key("escape") is True
    assert "A question" in _text(pane)
    assert pane.handle_key("escape") is False, "the container exits from the list"


def test_detail_failure_is_contained_and_escape_still_works() -> None:
    api = Api()
    api.list_payload["items"] = [_row("h-1", "A question")]
    api.list_payload["total_count"] = 1
    api.detail_status = 500
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")

    text = _text(pane)
    assert "unavailable: Server error (HTTP 500): detail exploded." in text
    assert "the list is still usable" in text
    assert "A question" in text, "the list row supplies the title while the fetch fails"
    assert pane.status() == "detail · unavailable"
    assert pane.handle_key("escape") is True
    assert "A question" in _text(pane)


def test_the_api_key_is_never_rendered() -> None:
    api = Api()
    api.list_payload["items"] = [_row("h-1", "A question")]
    api.list_payload["total_count"] = 1
    api.details["h-1"] = _detail("h-1", "A question")
    pane = _pane(api)
    pane.load()
    list_text = _text(pane)
    pane.handle_key("enter")
    detail_text = _text(pane)

    assert API_KEY not in list_text
    assert API_KEY not in detail_text
