"""Tests for the Memories pane in ``lucent-cli browse``.

The HTTP layer is mocked at the transport boundary, so the pane runs through
the real :class:`~lucent.cli.client.ApiClient` and the real search helpers in
:mod:`lucent.cli.commands.memory` — the reuse the pane exists to make. A fake
monotonic clock makes the debounce deterministic: two keystrokes inside
:data:`~lucent.cli.panes.memories.DEBOUNCE_SECONDS` cost one request, and the
test can say exactly when that request happens.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.panes import Pane, build_panes
from lucent.cli.panes.memories import (
    DEBOUNCE_SECONDS,
    MAX_LIMIT,
    MemoriesPane,
)

API_KEY = "sk-live-never-render-me"

SEARCH = "/api/search"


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


class Recorder:
    """Every request the pane made, with its query parameters."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    @property
    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]

    @property
    def count(self) -> int:
        return len(self.requests)

    def last_params(self) -> dict[str, str]:
        return dict(self.requests[-1].url.params)


def _memory(
    memory_id: str,
    *,
    memory_type: str = "experience",
    importance: int = 5,
    content: str = "a memory",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": memory_id,
        "type": memory_type,
        "importance": importance,
        "content": content,
        "content_truncated": False,
        "tags": tags or [],
        "username": "Kahinton",
        "created_at": "2026-12-15T10:00:00+00:00",
        "updated_at": "2026-12-15T11:00:00+00:00",
        "lifecycle_stage": None,
        "last_accessed_at": None,
        "access_count": 0,
        "related_memory_ids": [],
    }


def _search_payload(
    memories: list[dict[str, Any]],
    *,
    total: int | None = None,
    has_more: bool = False,
) -> dict[str, Any]:
    return {
        "memories": memories,
        "total_count": len(memories) if total is None else total,
        "offset": 0,
        "limit": MAX_LIMIT,
        "has_more": has_more,
    }


def _client(
    *,
    search: Mapping[str, Any] | None = None,
    detail: Mapping[str, Any] | None = None,
    search_status: int = 200,
    detail_status: int = 200,
    recorder: Recorder | None = None,
) -> ApiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.requests.append(request)
        path = request.url.path
        if path == SEARCH:
            if search_status >= 400:
                return httpx.Response(search_status, json={"error": "search exploded"})
            return httpx.Response(200, json=dict(search or _search_payload([])))
        if path.startswith("/api/memories/"):
            if detail_status >= 400:
                return httpx.Response(detail_status, json={"error": "detail exploded"})
            return httpx.Response(200, json=dict(detail or {}))
        return httpx.Response(404, json={"error": f"no fake for {path}"})

    return ApiClient(
        CliConfig(host="http://lucent.test", api_key=API_KEY),
        transport=httpx.MockTransport(handler),
        retries=0,
    )


def _pane(client: ApiClient, clock: Clock | None = None) -> MemoriesPane:
    return MemoriesPane(client=client, monotonic=clock or Clock())


def _text(pane: MemoriesPane, width: int = 140) -> str:
    return "\n".join(pane.render(width))


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_pane_declares_the_protocol_with_manual_refresh() -> None:
    pane = MemoriesPane(client=_client())
    assert isinstance(pane, Pane)
    assert pane.key == "memories"
    assert pane.title == "Memories"
    assert pane.refresh_seconds is None, "results must not shift under the cursor"


def test_registry_offers_the_memories_pane_after_the_existing_panes() -> None:
    panes = build_panes()
    keys = [pane.key for pane in panes]
    assert "memories" in keys
    assert keys.index("memories") > keys.index("activity"), "appended, not inserted"


# ---------------------------------------------------------------------------
# Search state
# ---------------------------------------------------------------------------


def test_search_rows_show_type_importance_preview_and_tags() -> None:
    payload = _search_payload(
        [
            _memory(
                "m-1",
                memory_type="technical",
                importance=9,
                content="The browse container owns the alternate screen.",
                tags=["cli", "tui"],
            ),
            _memory("m-2", memory_type="goal", importance=3, content="Ship the pane."),
        ],
        total=2,
    )
    pane = _pane(_client(search=payload))
    pane.load()
    lines = pane.render(120)
    text = "\n".join(lines)

    assert "technical" in text
    assert "9" in text
    assert "owns the alternate screen" in text
    assert "#cli" in text and "#tui" in text
    assert "goal" in text and "Ship the pane." in text
    assert "2 results (2 total)" in text
    # The query line is the last line of the body.
    assert lines[-1].startswith("/ ")


def test_empty_query_asks_for_recent_memories_without_a_query_parameter() -> None:
    recorder = Recorder()
    pane = _pane(_client(search=_search_payload([_memory("m-1")]), recorder=recorder))
    pane.load()

    params = recorder.last_params()
    assert "query" not in params, "an empty query is the recent list, not a search"
    assert params["limit"] == str(MAX_LIMIT)
    assert "recent" in pane.status()


def test_a_typed_query_reaches_the_server_as_a_query_parameter() -> None:
    recorder = Recorder()
    clock = Clock()
    pane = _pane(_client(recorder=recorder), clock)
    pane.load()

    assert pane.handle_key("/") is True
    for char in "pane":
        pane.handle_key(char)
    clock.advance(DEBOUNCE_SECONDS + 0.01)
    assert pane.tick() is True

    assert recorder.last_params()["query"] == "pane"
    assert recorder.count == 2, "one load plus one debounced query"


def test_the_server_cap_is_reported_with_the_server_total() -> None:
    memories = [_memory(f"m-{index}") for index in range(MAX_LIMIT)]
    payload = _search_payload(memories, total=809, has_more=True)
    pane = _pane(_client(search=payload))
    pane.load()
    text = _text(pane)

    assert f"{MAX_LIMIT} results (809 total)" in text
    assert f"server capped at {MAX_LIMIT}" in text


def test_the_list_never_draws_more_than_one_window() -> None:
    memories = [_memory(f"m-{index}") for index in range(MAX_LIMIT)]
    pane = _pane(_client(search=_search_payload(memories, total=50)))
    pane.load()
    pane.handle_key("G")  # jump to the last row

    lines = pane.render(120)
    rows = [line for line in lines if line.startswith("> ") or line.startswith("  ") and "…" not in line]
    # A window plus at most the two overflow markers, never all fifty rows.
    assert len(rows) <= 12 + 1
    assert "below" not in "\n".join(lines), "the cursor is at the bottom"
    assert any(line.startswith("> ") for line in lines), "the selected row is marked"


# ---------------------------------------------------------------------------
# Detail state
# ---------------------------------------------------------------------------


def _detail_payload(memory_id: str, content: str) -> dict[str, Any]:
    return {
        "id": memory_id,
        "type": "technical",
        "importance": 8,
        "username": "Kahinton",
        "created_at": "2026-12-14T09:00:00+00:00",
        "updated_at": "2026-12-15T09:30:00+00:00",
        "lifecycle_stage": "active",
        "last_accessed_at": "2026-12-15T12:00:00+00:00",
        "access_count": 4,
        "tags": ["cli", "pane"],
        "related_memory_ids": ["r-1", "r-2"],
        "metadata": {"category": "devops", "source": "self-dev"},
        "content": content,
    }


def test_detail_shows_every_field_and_the_complete_untruncated_content() -> None:
    content = " ".join(f"word{index}" for index in range(1200))
    pane = _pane(
        _client(
            search=_search_payload([_memory("m-1", content="short list preview")]),
            detail=_detail_payload("m-1", content),
        )
    )
    pane.load()
    assert pane.handle_key("enter") is True

    lines = pane.render(100)
    text = "\n".join(lines)

    assert "technical" in text
    assert "importance" in text and "8" in text
    assert "Kahinton" in text
    assert "2026-12-14T09:00:00+00:00" in text
    assert "2026-12-15T09:30:00+00:00" in text
    assert "active" in text
    assert "cli, pane" in text
    assert "r-1" in text and "r-2" in text
    assert '"category": "devops"' in text
    assert "word1199" in text, "the tail of the content is present"

    # Nothing was dropped or truncated: reflow only.
    assert " ".join(content.split()) in " ".join(text.split())
    assert "…" not in text, "detail never elides"
    assert all(len(line) <= 100 for line in lines)


def test_detail_is_not_windowed_so_the_container_can_scroll_it() -> None:
    content = "\n".join(f"line {index}" for index in range(80))
    pane = _pane(
        _client(
            search=_search_payload([_memory("m-1")]),
            detail=_detail_payload("m-1", content),
        )
    )
    pane.load()
    pane.handle_key("enter")

    lines = pane.render(100)
    assert len(lines) > 80, "every line is returned; the container scrolls"
    assert "line 79" in "\n".join(lines)


def test_a_failing_detail_renders_inline_and_escape_still_works() -> None:
    pane = _pane(
        _client(
            search=_search_payload([_memory("m-1")]),
            detail_status=500,
        )
    )
    pane.load()
    pane.handle_key("enter")

    text = _text(pane)
    assert "unavailable:" in text
    assert "detail" in pane.status()
    assert pane.handle_key("escape") is True
    assert "Escape back" not in _text(pane), "back in the list"


# ---------------------------------------------------------------------------
# Cursor and query preservation
# ---------------------------------------------------------------------------


def test_escape_returns_to_the_list_with_cursor_and_query_intact() -> None:
    clock = Clock()
    memories = [
        _memory(f"m-{index}", content=f"memory number {index}")
        for index in range(5)
    ]
    pane = _pane(
        _client(
            search=_search_payload(memories, total=5),
            detail=_detail_payload("m-2", "full content for m-2"),
        ),
        clock,
    )
    pane.load()

    pane.handle_key("/")
    for char in "mem":
        pane.handle_key(char)
    clock.advance(DEBOUNCE_SECONDS + 0.01)
    assert pane.tick() is True
    assert pane.handle_key("escape") is True, "Escape first leaves the query, not the app"

    pane.handle_key("j")
    pane.handle_key("j")
    assert pane._cursor == 2  # noqa: SLF001 — the state under test

    assert pane.handle_key("enter") is True
    assert "full content for m-2" in _text(pane)

    assert pane.handle_key("escape") is True
    assert pane._cursor == 2, "the cursor survived the round trip"  # noqa: SLF001
    assert pane._query == "mem", "the query survived the round trip"  # noqa: SLF001
    assert pane._mode == "search"  # noqa: SLF001


def test_a_new_query_resets_the_cursor_but_a_refresh_does_not() -> None:
    memories = [_memory(f"m-{index}") for index in range(5)]
    clock = Clock()
    recorder = Recorder()
    pane = _pane(_client(search=_search_payload(memories, total=5), recorder=recorder), clock)
    pane.load()
    pane.handle_key("j")
    pane.handle_key("j")
    assert pane._cursor == 2  # noqa: SLF001

    pane.handle_key("r")  # same query: cursor stays
    assert pane._cursor == 2  # noqa: SLF001

    pane.handle_key("/")
    pane.handle_key("x")
    clock.advance(DEBOUNCE_SECONDS + 0.01)
    pane.tick()
    assert pane._cursor == 0, "a different result set starts at the top"  # noqa: SLF001


# ---------------------------------------------------------------------------
# Debounce
# ---------------------------------------------------------------------------


def test_two_fast_keystrokes_cost_exactly_one_request() -> None:
    recorder = Recorder()
    clock = Clock()
    pane = _pane(_client(recorder=recorder), clock)
    pane.load()
    baseline = recorder.count

    pane.handle_key("/")
    pane.handle_key("p")
    clock.advance(0.05)
    pane.handle_key("a")

    assert recorder.count == baseline, "a keystroke is not a request"
    assert pane.tick() is False, "the debounce has not elapsed"

    clock.advance(DEBOUNCE_SECONDS)
    assert pane.tick() is True
    assert recorder.count == baseline + 1, "the burst produced one request"
    assert recorder.last_params()["query"] == "pa"

    assert pane.tick() is False, "the request is not repeated"
    assert recorder.count == baseline + 1


def test_enter_flushes_a_pending_query_before_opening() -> None:
    recorder = Recorder()
    clock = Clock()
    pane = _pane(
        _client(
            search=_search_payload([_memory("m-1")]),
            detail=_detail_payload("m-1", "the whole thing"),
            recorder=recorder,
        ),
        clock,
    )
    pane.load()
    pane.handle_key("/")
    pane.handle_key("z")  # still inside the debounce window
    assert pane.handle_key("enter") is True

    queries = [
        dict(request.url.params).get("query")
        for request in recorder.requests
        if request.url.path == SEARCH
    ]
    assert queries[-1] == "z", "the pending query was sent, not skipped"
    assert "the whole thing" in _text(pane)


# ---------------------------------------------------------------------------
# Empty and error states
# ---------------------------------------------------------------------------


def test_empty_result_set_explains_itself_and_keeps_the_query_line() -> None:
    pane = _pane(_client(search=_search_payload([], total=0)))
    pane.load()
    lines = pane.render(100)
    text = "\n".join(lines)

    assert "0 results (0 total)" in text
    assert "No memories to show." in text
    assert lines[-1].startswith("/ ")


def test_a_query_with_no_matches_names_the_query() -> None:
    clock = Clock()
    pane = _pane(_client(search=_search_payload([], total=0)), clock)
    pane.load()
    pane.handle_key("/")
    for char in "xyzzy":
        pane.handle_key(char)
    clock.advance(DEBOUNCE_SECONDS + 0.01)
    pane.tick()

    assert "No memories matched 'xyzzy'." in _text(pane)


def test_a_failing_search_renders_inline_and_the_pane_stays_alive() -> None:
    pane = _pane(_client(search_status=500))
    pane.load()

    text = _text(pane)
    assert "memory search failed:" in text
    assert "exploded" in text
    assert pane.status().startswith("error")
    lines = pane.render(100)
    assert lines[-1].startswith("/ "), "the query line survives an error"

    # Still usable: a refresh is a fresh attempt, and the failure is not sticky.
    pane.load()
    assert "memory search failed:" in _text(pane)


def test_only_reads_are_issued() -> None:
    recorder = Recorder()
    pane = _pane(
        _client(
            search=_search_payload([_memory("m-1")]),
            detail=_detail_payload("m-1", "content"),
            recorder=recorder,
        )
    )
    pane.load()
    pane.handle_key("enter")
    assert recorder.count >= 2
    assert {request.method for request in recorder.requests} == {"GET"}


# ---------------------------------------------------------------------------
# Secrets and rendering hygiene
# ---------------------------------------------------------------------------


def test_the_api_key_never_appears_in_any_rendered_or_status_line() -> None:
    clock = Clock()
    pane = _pane(
        _client(
            search=_search_payload([_memory("m-1")]),
            detail=_detail_payload("m-1", "content"),
        ),
        clock,
    )
    pane.load()
    surfaces = [_text(pane), pane.status(), repr(list(pane.render(40)))]
    pane.handle_key("enter")
    surfaces += [_text(pane), pane.status(), repr(list(pane.render(40)))]

    for surface in surfaces:
        assert API_KEY not in surface


def test_render_fits_the_width_and_emits_no_ansi() -> None:
    pane = _pane(
        _client(
            search=_search_payload(
                [_memory("m-1", content="x" * 400, tags=["one", "two", "three"])],
                total=1,
            )
        )
    )
    pane.load()
    for width in (24, 40, 80, 120):
        lines = pane.render(width)
        assert lines
        assert all(len(line) <= width for line in lines), f"overflow at {width}"
        assert "\x1b" not in "\n".join(lines)


# ---------------------------------------------------------------------------
# Type filter (the one filter that was cheap)
# ---------------------------------------------------------------------------


def test_t_cycles_the_type_filter_and_researches() -> None:
    recorder = Recorder()
    pane = _pane(_client(search=_search_payload([_memory("m-1")]), recorder=recorder))
    pane.load()
    assert "type" not in recorder.last_params()

    pane.handle_key("t")
    assert recorder.last_params()["type"] == "experience"
    assert "type: experience" in _text(pane)

    for _ in range(5):  # experience, technical, procedural, goal, individual
        pane.handle_key("t")
    assert "type" not in recorder.last_params(), "the cycle wraps back to no filter"


def test_t_while_typing_types_a_t_instead_of_filtering() -> None:
    clock = Clock()
    recorder = Recorder()
    pane = _pane(_client(search=_search_payload([_memory("m-1")]), recorder=recorder), clock)
    pane.load()
    pane.handle_key("/")
    pane.handle_key("t")

    assert pane._query == "t"  # noqa: SLF001
    assert "type" not in recorder.last_params(), "no filter was applied"


# ---------------------------------------------------------------------------
# Capture declaration (the footer's INSERT contract)
# ---------------------------------------------------------------------------


def test_the_pane_declares_capture_exactly_while_the_query_line_is_focused() -> None:
    pane = _pane(_client(search=_search_payload([_memory("m-1")])))
    pane.load()
    assert pane.capturing is False, "the list is navigating: q still quits"

    assert pane.handle_key("/") is True
    assert pane.capturing is True

    pane.handle_key("q")
    assert pane.capturing is True, "typing keeps the query line focused"

    assert pane.handle_key("escape") is True
    assert pane.capturing is False


def test_the_footer_says_insert_while_the_query_is_focused() -> None:
    from lucent.cli.browse import BrowseState

    pane = _pane(_client(search=_search_payload([_memory("m-1")])))
    state = BrowseState([pane], monotonic=Clock(), wall=lambda: 1_700_000_000.0)

    navigating = state.footer_text(200)
    assert "q quit" in navigating, navigating

    pane.handle_key("/")
    focused = state.footer_text(200)
    assert "INSERT — Esc to navigate" in focused, focused
    assert "q quit" not in focused, "q types into the query here, it does not quit"

