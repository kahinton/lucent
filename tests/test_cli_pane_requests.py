"""Tests for the Requests pane in ``lucent-cli browse``.

The HTTP layer is mocked at the transport boundary, so the pane runs through
the real :class:`~lucent.cli.client.ApiClient` and the real request/task
helpers it reuses. A fixed wall clock makes every age deterministic, and a fake
monotonic clock drives the auto-refresh gate through the real
:class:`~lucent.cli.browse.BrowseState` rather than through a reimplementation
of its timing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from lucent.cli.browse import BrowseState
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.panes import Pane, build_panes
from lucent.cli.panes.requests import (
    FILTER_ORDER,
    FILTER_STATUSES,
    REFRESH_SECONDS,
    RequestsPane,
)

API_KEY = "sk-live-never-render-me"
REQUESTS = "/api/requests"

#: Every age assertion is relative to this instant.
NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class Clock:
    """A monotonic clock the test advances by hand."""

    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class Api:
    """A mutable fake server: list page, per-request details, and failures."""

    def __init__(self) -> None:
        self.list_payload: dict[str, Any] = {
            "items": [],
            "total_count": 0,
            "offset": 0,
            "limit": 200,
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
            if path == REQUESTS:
                if self.list_status >= 400:
                    return httpx.Response(
                        self.list_status, json={"detail": "list exploded"}
                    )
                return httpx.Response(200, json=self.list_payload)
            if path.startswith(REQUESTS + "/"):
                request_id = path[len(REQUESTS) + 1 :]
                if self.detail_status >= 400:
                    return httpx.Response(
                        self.detail_status, json={"detail": "detail exploded"}
                    )
                payload = self.details.get(request_id)
                if payload is None:
                    return httpx.Response(404, json={"detail": "no such request"})
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={"detail": f"no fake for {path}"})

        return ApiClient(
            CliConfig(host="http://lucent.test", api_key=API_KEY),
            transport=httpx.MockTransport(handler),
            retries=0,
        )


def _row(
    request_id: str,
    title: str,
    *,
    status: str = "pending",
    created_at: str = "2026-12-16T11:00:00+00:00",
    task_count: int = 0,
    completed: int = 0,
    running: int = 0,
    failed: int = 0,
) -> dict[str, Any]:
    """One ``GET /api/requests`` row, with the counts the pane reads."""
    return {
        "id": request_id,
        "title": title,
        "status": status,
        "source": "user",
        "created_at": created_at,
        "updated_at": created_at,
        "task_count": task_count,
        "tasks_completed": completed,
        "tasks_running": running,
        "tasks_failed": failed,
    }


def _task(
    task_id: str,
    title: str,
    *,
    status: str = "completed",
    error: str | None = None,
    result: str | None = None,
    result_structured: Any = None,
    result_summary: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    task = {
        "id": task_id,
        "title": title,
        "status": status,
        "error": error,
        "result": result,
        "result_structured": result_structured,
        "result_summary": result_summary,
        "sub_tasks": [],
    }
    task.update(extra)
    return task


def _detail(
    request_id: str,
    title: str,
    *,
    tasks: list[dict[str, Any]],
    tree: list[dict[str, Any]] | None = None,
    description: str | None = None,
    review_count: int = 0,
    max_reviews: int = 3,
    stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "id": request_id,
        "title": title,
        "status": "in_progress",
        "source": "user",
        "created_at": "2026-12-16T11:00:00+00:00",
        "updated_at": "2026-12-16T11:30:00+00:00",
        "description": description,
        "review_count": review_count,
        "max_reviews": max_reviews,
        "stats": stats
        or {
            "total": len(tasks),
            "pending": 0,
            "running": 0,
            "completed": len(tasks),
            "failed": 0,
        },
        "tasks": tasks,
        "task_tree": tree if tree is not None else tasks,
    }


def _pane(api: Api) -> RequestsPane:
    return RequestsPane(
        client=api.client(),
        now=lambda: NOW,
    )


def _text(pane: RequestsPane, width: int = 120) -> str:
    return "\n".join(pane.render(width))


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_pane_declares_the_protocol_and_auto_refreshes_only_the_list() -> None:
    pane = RequestsPane(client=Api().client())
    assert isinstance(pane, Pane)
    assert pane.key == "requests"
    assert pane.title == "Requests"
    assert pane.refresh_seconds == REFRESH_SECONDS


def test_registry_offers_the_requests_pane_second_in_the_tab_order() -> None:
    """Requests sits second: Activity · Requests · Memories · Handoffs · Definitions.

    That order is a product decision (it is the order the tab bar paints), so
    this asserts the whole sequence rather than one pane's position.
    """
    panes = build_panes()
    keys = [pane.key for pane in panes]
    assert keys == [
        "activity",
        "requests",
        "memories",
        "handoffs",
        "definitions",
    ], (
        "the tab order is intentional, not incidental: "
        "Activity · Requests · Memories · Handoffs · Definitions"
    )


# ---------------------------------------------------------------------------
# List level
# ---------------------------------------------------------------------------


def test_list_rows_show_title_status_age_and_compact_rollup() -> None:
    api = Api()
    api.list_payload = {
        "items": [
            _row(
                "r-1",
                "Ship the requests pane",
                status="in_progress",
                created_at="2026-12-16T09:53:00+00:00",
                task_count=5,
                completed=4,
                running=1,
                failed=0,
            )
        ],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    pane = _pane(api)
    pane.load()
    lines = pane.render(120)
    text = "\n".join(lines)

    assert "Ship the requests pane" in text
    assert "in_progress" in text
    assert "2h 07m" in text, "age is computed from created_at"
    assert "4 done · 1 running · 0 failed" in text
    assert any(line.startswith("> ") for line in lines), "the cursor is visible"


def test_the_list_is_newest_first() -> None:
    api = Api()
    api.list_payload = {
        "items": [
            _row("r-old", "oldest", created_at="2026-12-16T09:00:00+00:00"),
            _row("r-new", "newest", created_at="2026-12-16T11:30:00+00:00"),
            _row("r-mid", "middle", created_at="2026-12-16T10:00:00+00:00"),
        ],
        "total_count": 3,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    pane = _pane(api)
    pane.load()
    text = _text(pane)

    assert text.index("newest") < text.index("middle") < text.index("oldest")


def test_pending_tasks_are_reported_as_queued_in_the_rollup() -> None:
    api = Api()
    api.list_payload = {
        "items": [
            _row("r-1", "Waiting on the daemon", task_count=3, completed=1, running=0)
        ],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    pane = _pane(api)
    pane.load()

    assert "1 done · 0 running · 0 failed · 2 queued" in _text(pane)


def test_the_status_filter_cycles_and_reaches_the_server_as_a_query() -> None:
    api = Api()
    api.list_payload = {
        "items": [_row("r-1", "a request")],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    pane = _pane(api)
    pane.load()

    expected = [FILTER_STATUSES[name] for name in FILTER_ORDER[1:]] + [None]
    for status in expected:
        assert pane.handle_key("f") is True
        params = api.last_params()
        if status is None:
            assert "status" not in params, "all sends no status parameter"
        else:
            assert params["status"] == status

    assert FILTER_ORDER[pane._filter_index] == "all", "the cycle wraps"
    assert "filter all" in pane.status()


def test_an_empty_list_says_so_without_faking_rows() -> None:
    pane = _pane(Api())
    pane.load()
    text = _text(pane)

    assert "No requests yet." in text
    assert "0 of 0 · filter all" == pane.status()


def test_a_list_failure_is_inline_and_retryable() -> None:
    api = Api()
    api.list_status = 500
    pane = _pane(api)
    state = BrowseState([pane], monotonic=Clock(), wall=lambda: 0.0)

    text = _text(pane)
    assert "requests unavailable:" in text
    assert "press r to retry" in text
    assert pane.status().startswith("error · ")

    api.list_status = 200
    api.list_payload = {
        "items": [_row("r-1", "back from the dead")],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    # ``r`` is the container's binding, not the pane's.
    assert state.dispatch_key("r") is False
    assert "back from the dead" in _text(pane)
    assert api.count == 2, "the retry was one request, not a loop"
    assert state.active_slot.status.startswith("1 of 1")


def test_the_container_refresh_rereads_the_footer_at_each_level() -> None:
    api = Api()
    api.list_payload = {
        "items": [_row("r-1", "A request", task_count=1)],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    api.details["r-1"] = _detail(
        "r-1", "A request", tasks=[_task("t-1", "A task", result="done")]
    )
    pane = _pane(api)
    state = BrowseState([pane], monotonic=Clock(), wall=lambda: 0.0)

    assert "filter all" in state.active_slot.status
    state.dispatch_key("enter")
    # Enter is the pane's own transition; the container cannot see it until
    # it refreshes. ``r`` deliberately falls through to that refresh.
    assert state.dispatch_key("r") is False
    assert state.active_slot.status.startswith("detail · 1 task")

    state.dispatch_key("enter")
    assert state.dispatch_key("r") is False
    assert state.active_slot.status.startswith("result · completed")


def test_list_refresh_keeps_the_cursor_on_the_same_request() -> None:
    api = Api()
    api.list_payload = {
        "items": [
            _row("r-1", "first", created_at="2026-12-16T09:00:00+00:00"),
            _row("r-2", "second", created_at="2026-12-16T10:00:00+00:00"),
        ],
        "total_count": 2,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    pane = _pane(api)
    pane.load()
    pane.handle_key("j")  # select r-1
    assert pane._cursor == 1

    # A new, newer request arrives; the cursor must stay on r-1, not on the row
    # index it used to occupy.
    api.list_payload = {
        "items": [
            _row("r-3", "brand new", created_at="2026-12-16T11:00:00+00:00"),
            *api.list_payload["items"],
        ],
        "total_count": 3,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    pane.load()

    assert pane._items[pane._cursor]["id"] == "r-1"


# ---------------------------------------------------------------------------
# Detail level
# ---------------------------------------------------------------------------


def test_enter_shows_description_budget_stats_and_every_task_error() -> None:
    failed = _task(
        "t-failed",
        "The task that broke",
        status="failed",
        error="sandbox refused the mount",
    )
    done = _task("t-done", "The task that worked", result="output")
    done["sub_tasks"] = [failed]
    running = _task("t-running", "Still going", status="running")

    api = Api()
    api.list_payload = {
        "items": [_row("r-1", "A request with a tree", task_count=3)],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    api.details["r-1"] = _detail(
        "r-1",
        "A request with a tree",
        tasks=[done, failed, running],
        tree=[done, running],
        description="First line of the brief\nsecond line with the detail",
        review_count=1,
        max_reviews=3,
        stats={
            "total": 3,
            "pending": 0,
            "running": 1,
            "completed": 1,
            "failed": 1,
        },
    )

    pane = _pane(api)
    pane.load()
    assert pane.handle_key("enter") is True
    assert pane.refresh_seconds is None, "detail does not auto-refresh"

    lines = pane.render(120)
    text = "\n".join(lines)
    assert "First line of the brief" in text
    assert "second line with the detail" in text
    assert "2 of 3 reviews remaining (used 1)" in text
    assert "3 total · 0 pending/planned · 1 running · 1 completed · 1 failed" in text
    assert "t-failed" in text and "sandbox refused the mount" in text
    assert "The task that broke" in text
    # The first failed task is selected: opening a request usually means
    # looking for what broke.
    assert pane._task_rows[pane._task_cursor][1]["id"] == "t-failed"
    assert pane.status() == "detail · 3 tasks · 1 failed"


def test_a_failing_detail_renders_inline_and_escape_returns_to_the_list() -> None:
    api = Api()
    api.list_payload = {
        "items": [
            _row("r-1", "first", created_at="2026-12-16T09:00:00+00:00"),
            _row("r-2", "second", created_at="2026-12-16T10:00:00+00:00"),
        ],
        "total_count": 2,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    api.details["r-1"] = _detail("r-1", "first", tasks=[])
    api.detail_status = 500

    pane = _pane(api)
    pane.load()
    pane.handle_key("j")  # cursor on r-1, the older row
    pane.handle_key("enter")

    text = _text(pane)
    assert "unavailable:" in text
    assert "the list is still usable; press Escape" in text
    assert pane.status() == "detail · unavailable"

    assert pane.handle_key("escape") is True
    assert pane._mode == "list"
    assert pane._items[pane._cursor]["id"] == "r-1", "the list cursor was preserved"


def test_task_selection_moves_with_n_and_p_and_opens_that_tasks_result() -> None:
    first = _task("t-1", "First", result="first output")
    second = _task("t-2", "Second", result="second output")

    api = Api()
    api.list_payload = {
        "items": [_row("r-1", "Two tasks")],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    api.details["r-1"] = _detail("r-1", "Two tasks", tasks=[first, second])

    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    assert pane._task_rows[pane._task_cursor][1]["id"] == "t-1"

    assert pane.handle_key("n") is True
    assert pane._task_rows[pane._task_cursor][1]["id"] == "t-2"
    assert pane.handle_key("p") is True
    assert pane._task_rows[pane._task_cursor][1]["id"] == "t-1"

    pane.handle_key("n")
    pane.handle_key("enter")
    text = _text(pane)
    assert "second output" in text
    assert "first output" not in text


# ---------------------------------------------------------------------------
# Result level
# ---------------------------------------------------------------------------


def _one_task_detail(task: dict[str, Any]) -> Api:
    api = Api()
    api.list_payload = {
        "items": [_row("r-1", "One task")],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    api.details["r-1"] = _detail("r-1", "One task", tasks=[task])
    return api


def test_enter_on_a_task_shows_the_wrapped_result_and_escape_walks_back() -> None:
    body = " ".join(f"chunk-{index:03d}" for index in range(400)) + " TAIL-MARKER"
    api = _one_task_detail(_task("t-1", "Produced something", result=body))
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")

    assert pane.handle_key("enter") is True
    assert pane._mode == "result"
    lines = pane.render(100)
    text = "\n".join(lines)

    assert "TAIL-MARKER" in text, "the end of the result was not clipped away"
    assert text.count("chunk-") == 400, "wrapping lost no output"
    assert all(len(line) <= 100 for line in lines)
    assert pane.status() == "result · completed"
    assert pane.refresh_seconds is None, "a result being read must not shift"

    assert pane.handle_key("escape") is True
    assert pane._mode == "detail"
    assert pane.handle_key("escape") is True
    assert pane._mode == "list"
    assert pane.handle_key("escape") is False, "only the list declines Escape"


def test_a_failed_task_without_a_result_shows_its_error_not_an_empty_screen() -> None:
    api = _one_task_detail(
        _task("t-1", "Broke", status="failed", error="container exited with 137")
    )
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    pane.handle_key("enter")

    text = _text(pane)
    assert "error (the task has no result)" in text
    assert "container exited with 137" in text
    assert "(no result recorded)" not in text


def test_a_truncation_marker_is_shown_prominently_and_not_as_the_end() -> None:
    body = "prefix output\n… [truncated — full output is on the request page]"
    api = _one_task_detail(_task("t-1", "Long output", result=body))
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    pane.handle_key("enter")

    text = _text(pane)
    assert "!! RESULT TRUNCATED — THIS IS NOT THE END" in text
    assert "You are reading an excerpt." in text
    assert text.rstrip().endswith(
        "-- end of the returned excerpt; the result continues --"
    )
    assert pane.status() == "result · completed · TRUNCATED"


def test_truncation_flags_report_exact_counts() -> None:
    task = _task(
        "t-1",
        "Huge output",
        result="0123456789" * 400,
        result_truncated=True,
        result_chars=50000,
        result_excerpt_chars=4000,
    )
    api = _one_task_detail(task)
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    pane.handle_key("enter")

    text = _text(pane)
    assert "4,000 of 50,000 characters returned" in text
    assert pane.status() == "result · completed · TRUNCATED"


def test_an_omitted_result_is_not_presented_as_an_empty_result() -> None:
    task = _task("t-1", "Stored but elided")
    task.update({"result_omitted": True, "result_bytes": 812345})
    api = _one_task_detail(task)
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    pane.handle_key("enter")

    text = _text(pane)
    assert "!! RESULT OMITTED — THIS IS NOT AN EMPTY RESULT" in text
    assert "812,345 bytes" in text
    assert "did produce output" in text
    assert "(no result recorded)" not in text
    assert pane.status() == "result · completed · OMITTED"


def test_a_result_that_merely_mentions_truncation_is_not_flagged() -> None:
    body = "The log handler caps output; we discussed output truncation afterwards."
    api = _one_task_detail(_task("t-1", "A discussion", result=body))
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")
    pane.handle_key("enter")

    text = _text(pane)
    assert "RESULT TRUNCATED" not in text
    assert "RESULT OMITTED" not in text
    assert pane.status() == "result · completed"


# ---------------------------------------------------------------------------
# Auto-refresh gating
# ---------------------------------------------------------------------------


def test_auto_refresh_runs_in_the_list_and_stops_inside_detail_and_result() -> None:
    clock = Clock()
    api = Api()
    api.list_payload = {
        "items": [_row("r-1", "A request", task_count=1)],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    api.details["r-1"] = _detail(
        "r-1", "A request", tasks=[_task("t-1", "A task", result="done")]
    )
    pane = RequestsPane(client=api.client(), now=lambda: NOW)
    state = BrowseState([pane], monotonic=clock, wall=lambda: 0.0)

    # The container's first refresh already loaded the list.
    assert state.active_slot.loaded_once
    before = api.count
    clock.advance(REFRESH_SECONDS + 0.5)
    assert state.maybe_auto_refresh() is True
    assert api.count == before + 1, "the list polls on its interval"

    # Entering the detail level consumes the key and stops the timer.
    assert state.dispatch_key("enter") is False
    assert pane.refresh_seconds is None
    before = api.count
    clock.advance(REFRESH_SECONDS * 100)
    assert state.maybe_auto_refresh() is False
    assert api.count == before, "a detail page must not reload under the reader"

    # Same for the result level.
    assert state.dispatch_key("enter") is False
    assert pane._mode == "result"
    before = api.count
    clock.advance(REFRESH_SECONDS * 100)
    assert state.maybe_auto_refresh() is False
    assert api.count == before

    # Back to the list, the timer resumes.
    state.dispatch_key("escape")
    state.dispatch_key("escape")
    assert pane._mode == "list"
    assert pane.refresh_seconds == REFRESH_SECONDS
    clock.advance(REFRESH_SECONDS + 0.5)
    assert state.maybe_auto_refresh() is True
