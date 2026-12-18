"""Tests for the Activity pane in ``lucent-cli browse``.

The HTTP layer is mocked at the transport boundary, so the pane is driven
through the real :class:`~lucent.cli.client.ApiClient` and the real
:func:`~lucent.cli.commands.activity._gather_background` — the reuse the pane
exists to make. Each section's endpoint is served independently, which is what
lets one failing path be tested in isolation.

A fixed clock keeps every age deterministic.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.panes import Pane, build_panes
from lucent.cli.panes.activity import HEADINGS, ActivityPane

NOW = datetime(2026, 12, 16, 2, 0, 0, tzinfo=timezone.utc)

EVENTS = "/api/requests/events"
QUEUE = "/api/requests/queue"
SCHEDULES = "/api/schedules"


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _event(
    event_type: str,
    task_id: str,
    task_title: str,
    request_title: str,
    at: datetime,
) -> dict[str, Any]:
    return {
        "event_type": event_type,
        "task_id": task_id,
        "task_title": task_title,
        "request_title": request_title,
        "created_at": _iso(at),
    }


def _full_payloads() -> dict[str, Any]:
    """One realistic response per endpoint, with every section populated."""
    return {
        "/api/schedules/summary": {
            "total": 13,
            "active": 10,
            "paused": 3,
            "completed": 0,
            "due_now": 0,
        },
        QUEUE: {
            "items": [
                {
                    "id": "q-old",
                    "request_id": "req-old",
                    "title": "Old queued task",
                    "request_title": "Old request",
                    "created_at": _iso(NOW - timedelta(hours=3)),
                    "status": "pending",
                    "request_status": "pending",
                    "request_approval_status": "pending_approval",
                },
                {
                    "id": "q-new",
                    "request_id": "req-new",
                    "title": "Newer queued task",
                    "request_title": "Newer request",
                    "created_at": _iso(NOW - timedelta(minutes=12)),
                    "status": "planned",
                    "request_status": "planned",
                    "request_approval_status": "none",
                },
            ],
            "total_count": 2,
            "offset": 0,
            "limit": 100,
            "has_more": False,
        },
        "/api/requests/queue/pending": {"total_count": 0},
        "/api/definitions/proposals": {
            "total": 1,
            "agents": [],
            "skills": [{"id": "proposal-1"}],
            "hooks": [],
            "mcp_servers": [],
            "managed_tools": [],
        },
        # Paginated on purpose: two rows on the page, three open in total. The
        # pane must report ``total_count``, never ``len(items)``.
        "/api/handoffs": {
            "items": [
                {"id": "h-open-1", "status": "open"},
                {"id": "h-open-2", "status": "open"},
            ],
            "total_count": 3,
            "offset": 0,
            "limit": 1,
            "has_more": True,
        },
        "/api/handoffs/attention-count": {"count": 3},
        EVENTS: [
            _event(
                "remote_started",
                "task-running",
                "Run the activity pane",
                "CLI browse mode",
                NOW - timedelta(minutes=12),
            ),
            _event(
                "claimed",
                "task-running",
                "Run the activity pane",
                "CLI browse mode",
                NOW - timedelta(minutes=12),
            ),
            _event(
                "completed",
                "task-done",
                "Finished build step",
                "Build request",
                NOW - timedelta(minutes=40),
            ),
            _event(
                "failed",
                "task-failed",
                "Broken smoke task",
                "Smoke request",
                NOW - timedelta(minutes=90),
            ),
        ],
        SCHEDULES: {
            "items": [
                {
                    "id": "s1",
                    "title": "Cognitive Planning",
                    "enabled": True,
                    "status": "active",
                    "next_run_at": _iso(NOW + timedelta(minutes=10)),
                },
                {
                    "id": "s2",
                    "title": "Daily Debrief",
                    "enabled": True,
                    "status": "active",
                    "next_run_at": _iso(NOW + timedelta(hours=1, minutes=15)),
                },
                {
                    "id": "s3",
                    "title": "Paused workflow",
                    "enabled": False,
                    "status": "paused",
                    "next_run_at": None,
                },
            ]
        },
    }


def _empty_payloads() -> dict[str, Any]:
    return {
        "/api/schedules/summary": {
            "total": 0,
            "active": 0,
            "paused": 0,
            "completed": 0,
            "due_now": 0,
        },
        QUEUE: {
            "items": [],
            "total_count": 0,
            "offset": 0,
            "limit": 100,
            "has_more": False,
        },
        "/api/requests/queue/pending": {"total_count": 0},
        "/api/definitions/proposals": {
            "total": 0,
            "agents": [],
            "skills": [],
            "hooks": [],
            "mcp_servers": [],
            "managed_tools": [],
        },
        "/api/handoffs": {
            "items": [],
            "total_count": 0,
            "offset": 0,
            "limit": 1,
            "has_more": False,
        },
        "/api/handoffs/attention-count": {"count": 0},
        EVENTS: [],
        SCHEDULES: {"items": []},
    }


def _client(
    payloads: Mapping[str, Any],
    *,
    failures: frozenset[str] = frozenset(),
    recorder: list[str] | None = None,
) -> ApiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.append(request.method)
        path = request.url.path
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


def _pane(
    payloads: Mapping[str, Any],
    *,
    failures: frozenset[str] = frozenset(),
    now: Callable[[], datetime] = lambda: NOW,
) -> ActivityPane:
    return ActivityPane(client=_client(payloads, failures=failures), now=now)


def _text(pane: ActivityPane, width: int = 140) -> str:
    return "\n".join(pane.render(width))


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_activity_pane_declares_the_protocol_and_a_five_second_refresh() -> None:
    pane = ActivityPane()
    assert isinstance(pane, Pane)
    assert pane.key == "activity"
    assert pane.title == "Activity"
    assert pane.refresh_seconds == 5.0


def test_the_registry_offers_the_real_activity_pane() -> None:
    panes = build_panes()
    real = [pane for pane in panes if isinstance(pane, ActivityPane)]
    assert real, "the real pane is appended to the registry"
    assert real[0].key == "activity"
    assert real[0].title == "Activity"


# ---------------------------------------------------------------------------
# Every section renders, in order, with its count
# ---------------------------------------------------------------------------


def test_sections_render_in_order_with_counts_and_rows() -> None:
    pane = _pane(_full_payloads())
    pane.load()
    text = _text(pane)

    positions = [text.index(heading) for heading in HEADINGS]
    assert positions == sorted(positions), "sections must not be reordered"

    assert "RUNNING  1" in text
    assert "Run the activity pane" in text
    assert "CLI browse mode" in text
    assert "12m 00s" in text, "elapsed since claim is shown"

    assert "QUEUED  2" in text
    assert text.index("Old queued task") < text.index("Newer queued task")
    assert "3h 00m" in text
    assert "12m 00s" in text

    assert "NEEDS YOU  5" in text  # 1 approval + 1 proposal + 3 handoffs
    # The approval count is a scan of queued rows; no allowlisted route exposes
    # the server's own gate count, so the row says so instead of implying it.
    assert "request approvals      1  (queued rows; count not exposed)" in text
    assert "Old request" in text, "the approval names the request"
    assert "definition proposals   1  (skills 1)" in text
    assert "open handoffs          3" in text

    assert "SCHEDULER  10" in text
    assert "active 10 · due now 0 · paused 3" in text
    assert "in 10m 00s" in text
    assert "in 1h 15m" in text

    assert "RECENTLY FINISHED  2" in text
    assert "completed" in text
    assert "failed" in text
    assert "Broken smoke task" in text


def test_queue_rows_carry_the_wait_time_and_stay_oldest_first() -> None:
    pane = _pane(_full_payloads())
    pane.load()
    lines = pane.render(140)
    queued = [line for line in lines if "queued task" in line]
    assert queued
    assert queued[0].strip().startswith("3h 00m")
    assert queued[1].strip().startswith("12m 00s")


# ---------------------------------------------------------------------------
# NEEDS YOU counts: authoritative fields, not page lengths
# ---------------------------------------------------------------------------


def test_open_handoffs_use_total_count_from_the_smallest_page() -> None:
    """One row on the page, 161 open in the backlog: display 161, not 1."""
    payloads = _full_payloads()
    payloads["/api/handoffs"] = {
        "items": [{"id": "h-page-1", "status": "open"}],
        "total_count": 161,
        "offset": 0,
        "limit": 1,
        "has_more": True,
    }
    queried: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/handoffs":
            queried.append(dict(request.url.params))
        body = payloads.get(path)
        if body is None:
            return httpx.Response(404, json={"error": f"no fake for {path}"})
        return httpx.Response(200, json=body)

    api = ApiClient(
        CliConfig(host="http://lucent.test", api_key="test-key"),
        transport=httpx.MockTransport(handler),
        retries=0,
    )
    pane = ActivityPane(client=api, now=lambda: NOW)
    pane.load()
    text = _text(pane)

    assert "open handoffs          161" in text
    assert "open handoffs          1\n" not in text, "a page length is not a count"
    assert "NEEDS YOU  163" in text  # 1 approval + 1 proposal + 161 open
    assert queried == [{"status": "open", "limit": "1"}]


def test_a_truncated_approval_scan_is_shown_as_a_lower_bound() -> None:
    """179 queued rows, 100 scanned: the 1 approval found is a floor, not a total."""
    payloads = _full_payloads()
    payloads[QUEUE] = {
        "items": [
            {
                "id": "q-approval",
                "request_id": "req-approval",
                "request_title": "Awaiting approval",
                "created_at": _iso(NOW - timedelta(minutes=5)),
                "status": "planned",
                "request_status": "pending",
                "request_approval_status": "pending_approval",
            }
        ],
        "total_count": 179,
        "offset": 0,
        "limit": 100,
        "has_more": True,
    }
    pane = _pane(payloads)
    pane.load()
    text = _text(pane)

    assert "request approvals      1+" in text
    assert "scanned 1 of 179 queued rows; count not exposed" in text
    assert "request approvals      179" not in text, "queued rows are not approvals"
    assert "NEEDS YOU  5+" in text  # 1 approval (lower bound) + 1 proposal + 3 handoffs


def test_a_dead_handoffs_endpoint_degrades_only_the_handoff_row() -> None:
    pane = _pane(_full_payloads(), failures=frozenset({"/api/handoffs"}))
    pane.load()
    text = _text(pane)

    assert "open handoffs          unavailable" in text
    assert "request approvals      1" in text
    assert "definition proposals   1" in text
    assert "NEEDS YOU  2" in text, "the other two sources still count"
    assert pane.status().startswith("partial · ")


# ---------------------------------------------------------------------------
# Empty state
# ---------------------------------------------------------------------------


def test_empty_state_keeps_every_heading_and_shows_a_placeholder() -> None:
    pane = _pane(_empty_payloads())
    pane.load()
    text = _text(pane)

    for heading in HEADINGS:
        assert heading in text, f"{heading} must not vanish when it is empty"
    # Four empty sections plus the scheduler's empty next-fire list.
    assert text.count("(none)") == 5
    assert "SCHEDULER  0" in text
    assert pane.status() == "0 running · 0 queued · 0 need you · 0 schedules active"


# ---------------------------------------------------------------------------
# Partial failure
# ---------------------------------------------------------------------------


def test_one_dead_endpoint_renders_in_place_and_the_rest_still_render() -> None:
    pane = _pane(_full_payloads(), failures=frozenset({EVENTS}))
    pane.load()
    text = _text(pane)

    assert text.count("unavailable:") == 2, "RUNNING and RECENTLY FINISHED both read events"
    assert "RUNNING" in text
    assert "RECENTLY FINISHED" in text
    # The healthy sections still carry their data.
    assert "QUEUED  2" in text
    assert "Old queued task" in text
    assert "NEEDS YOU  5" in text
    assert "SCHEDULER  10" in text
    assert pane.status().startswith("partial · ")
    assert "2 queued" in pane.status()


def test_a_dead_background_endpoint_degrades_only_its_section() -> None:
    payloads = _full_payloads()
    pane = _pane(payloads, failures=frozenset({QUEUE}))
    pane.load()
    text = _text(pane)

    # The queue read feeds both QUEUED and the approval rows; both say why.
    assert "unavailable: the queue endpoint returned no data" in text
    assert "request approvals      unavailable" in text
    assert "RUNNING  1" in text
    assert "RECENTLY FINISHED  2" in text
    assert pane.status().startswith("partial · ")


def test_a_configuration_failure_never_raises_out_of_load(monkeypatch: Any) -> None:
    import lucent.cli.config as config_module

    def broken(**_: Any) -> Any:
        raise RuntimeError("no configuration available")

    monkeypatch.setattr(config_module, "resolve_config", broken)
    pane = ActivityPane()
    pane.load()

    text = _text(pane)
    for heading in HEADINGS:
        assert heading in text
    assert "unavailable: no configuration available" in text
    assert pane.status() == "unavailable"


# ---------------------------------------------------------------------------
# Event folding
# ---------------------------------------------------------------------------


def test_a_retried_task_reports_only_its_current_claim() -> None:
    events = [
        _event("claimed", "t1", "Retried task", "Retry request", NOW - timedelta(hours=1)),
        _event("retried", "t1", "Retried task", "Retry request", NOW - timedelta(hours=2)),
        _event("completed", "t1", "Retried task", "Retry request", NOW - timedelta(hours=3)),
        _event("claimed", "t1", "Retried task", "Retry request", NOW - timedelta(hours=4)),
    ]
    payloads = _empty_payloads()
    payloads[EVENTS] = events
    pane = _pane(payloads)
    pane.load()
    text = _text(pane)

    assert "RUNNING  1" in text
    assert "1h 00m" in text, "the newest claim, not the oldest"
    assert "RECENTLY FINISHED  1" in text, "the older completion still counts once"


def test_tool_events_do_not_end_a_running_task() -> None:
    events = [
        _event("output_created", "t1", "Working task", "Req", NOW - timedelta(minutes=5)),
        _event("claimed", "t1", "Working task", "Req", NOW - timedelta(minutes=30)),
    ]
    payloads = _empty_payloads()
    payloads[EVENTS] = events
    pane = _pane(payloads)
    pane.load()
    assert "RUNNING  1" in _text(pane)


# ---------------------------------------------------------------------------
# Rendering hygiene
# ---------------------------------------------------------------------------


def test_render_fits_the_width_and_emits_no_ansi() -> None:
    pane = _pane(_full_payloads())
    pane.load()
    lines = pane.render(40)
    assert lines
    assert all(len(line) <= 40 for line in lines)
    assert "\x1b" not in "\n".join(lines)


def test_the_pane_only_issues_reads() -> None:
    methods: list[str] = []
    pane = ActivityPane(client=_client(_full_payloads(), recorder=methods), now=lambda: NOW)
    pane.load()
    assert methods, "the pane must actually fetch"
    assert set(methods) == {"GET"}


# ---------------------------------------------------------------------------
# Status line
# ---------------------------------------------------------------------------


def test_status_line_summarises_every_known_count() -> None:
    pane = _pane(_full_payloads())
    pane.load()
    assert pane.status() == "1 running · 2 queued · 5 need you · 10 schedules active"
