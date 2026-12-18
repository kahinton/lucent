"""The Memories pane: a search-and-read surface, not a wall of text.

This pane answers one question — "what do I remember about X?" — in two states:

``SEARCH``
    A list of results, one row each: type, importance, a one-line preview and
    its tags. A count line above the rows reports how many rows this pane
    shows against the server's own total, and says so explicitly when the
    server capped the page. The query line is the last line of the body, so
    the thing being typed is always adjacent to the results it filters.
``DETAIL``
    One memory, whole: id, type, importance, owner, timestamps, lifecycle,
    tags, related ids, metadata, and the complete untruncated content. The
    container scrolls this state; the pane returns every line and clips
    nothing away.

The list is windowed by the pane rather than by the container. With up to 50
rows a plain body would push the query line off the bottom of the screen, and
a query line you have to scroll to is not a query line. :data:`WINDOW_ROWS`
keeps the list short enough that the count, the rows and the query line are on
screen together; the detail state is deliberately not windowed, because there
the content is the point and the container's own scrolling is the right tool.

Debounce
--------
Typing must not be a request per keystroke. :meth:`MemoriesPane.handle_key`
only marks the query dirty and records a deadline
(:data:`DEBOUNCE_SECONDS` in the future); :meth:`MemoriesPane.tick` issues the
one search that is due. A caller that has no timer can call ``tick`` from its
event loop, or let :meth:`MemoriesPane.load` flush the pending query — either
way a burst of keystrokes costs one request.

Reuse
-----
The wire format is not reimplemented here. ``/api/search`` is called through
:func:`lucent.cli.commands.memory._search_params` and its response is unwrapped
by :func:`lucent.cli.commands.memory._page`, so this pane sends exactly the
parameters and reads exactly the envelope that ``lucent-cli memory search``
does. The single detail read uses the same ``/api/memories/{id}`` path and the
same :class:`~lucent.cli.client.ApiClient` every other command uses. There is
no second HTTP client and no second notion of a memory.

The API key is never rendered: this module reads no configuration of its own,
and every line it returns is assembled from response fields.

Key conflict
------------
The container (:mod:`lucent.cli.browse`) binds ``j``/``k``, ``r``,
``Escape``, ``q``, digits and ``Tab`` globally and offers panes no key
dispatch, so :meth:`MemoriesPane.handle_key` is the pane's own input entry
point — reachable only once the container routes keys to the active pane. Two
consequences are intentional and documented rather than hidden:

* while the query line is focused, printable keys go into the query, so ``j``
  types ``j`` instead of scrolling — the pane owns those keys *only* in that
  state, and returns them otherwise;
* ``Escape`` while not editing, and ``j``/``k`` in the list, return ``False``
  from :meth:`handle_key` so the container's own binding still applies when
  nothing in the pane wants the key.
"""

from __future__ import annotations

import json
import textwrap
import time
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any

from lucent.cli.commands.memory import (
    MAX_LIMIT,
    MEMORIES_PATH,
    MEMORY_TYPES,
    SEARCH_PATH,
    _as_int,
    _page,
    _payload_dict,
    _preview,
    _search_params,
)

#: How long the query must be quiet before it becomes a request.
DEBOUNCE_SECONDS = 0.25

#: Result rows drawn at once. Small enough that the count line and the query
#: line stay on screen together on a 24-row terminal.
WINDOW_ROWS = 12

#: The query line's prompt and the caret shown while it is focused.
QUERY_PROMPT = "/ "
CARET = "▌"

SEARCH_MODE = "search"
DETAIL_MODE = "detail"

#: The type filter cycles through "no filter" first, then every server type.
TYPE_ORDER: tuple[str | None, ...] = (None, *MEMORY_TYPES)


def _reason(exc: BaseException) -> str:
    """One short, single-line reason from an exception."""
    text = " ".join(str(exc).split())
    if not text:
        return type(exc).__name__
    return text if len(text) <= 120 else text[:119] + "…"


def _clip(line: str, width: int) -> str:
    """Fit a rendered line to *width* columns without cutting mid-word."""
    if width <= 0:
        return ""
    if len(line) <= width:
        return line
    cut = line[:width]
    if line[width] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip()


def _wrap_block(text: str, width: int, indent: str = "  ") -> list[str]:
    """Reflow *text* to *width*, keeping every character.

    Whitespace is neither replaced nor dropped, so a wrapped line is the same
    text as the original, only reflowed — which is what lets the detail state
    promise "complete content" while still fitting the terminal.
    """
    usable = max(10, width - len(indent))
    wrapped = textwrap.TextWrapper(
        width=usable,
        replace_whitespace=False,
        drop_whitespace=False,
        break_long_words=True,
        break_on_hyphens=False,
    )
    lines: list[str] = []
    for raw in str(text).splitlines() or [""]:
        if not raw.strip():
            lines.append("")
            continue
        for part in wrapped.wrap(raw) or [""]:
            lines.append((indent + part).rstrip())
    return lines


class MemoriesPane:
    """Search memories, then read one without leaving the pane."""

    key = "memories"
    title = "Memories"
    #: Manual only: a search result set must not shift under the cursor.
    refresh_seconds: float | None = None
    #: True while the query line owns the keyboard. The container reads this
    #: to advertise "INSERT — Esc to navigate" instead of a `q quit` that
    #: would only type a character.
    capturing = property(lambda self: self._editing)

    def __init__(
        self,
        *,
        client: Any = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        #: Injected in tests (an :class:`ApiClient` over a mock transport).
        self._client = client
        self._clock = monotonic
        self._mode = SEARCH_MODE
        self._editing = False
        self._query = ""
        self._type_filter: str | None = None
        self._items: list[dict[str, Any]] = []
        self._total = 0
        self._has_more = False
        self._cursor = 0
        self._error: str | None = None
        self._loaded: tuple[str, str | None] | None = None
        self._pending = False
        self._due_at = 0.0
        self._selected_id: str | None = None
        self._selected_item: dict[str, Any] | None = None
        self._detail: dict[str, Any] | None = None
        self._detail_error: str | None = None

    # -- the pane contract -------------------------------------------------

    def load(self) -> None:
        """Fetch the current view. Failures become pane state, never raises."""
        if self._mode == DETAIL_MODE and self._selected_id is not None:
            self._load_detail(self._selected_id)
            return
        # A container refresh is also the moment to honour a pending query.
        self._search()

    def render(self, width: int) -> list[str]:
        if self._mode == DETAIL_MODE:
            return self._render_detail(width)
        return self._render_list(width)

    def status(self) -> str:
        if self._mode == DETAIL_MODE:
            item = self._detail or self._selected_item or {}
            if self._detail_error is not None:
                return "detail · unavailable"
            return (
                f"detail · {item.get('type') or '?'} · "
                f"importance {item.get('importance', '?')}"
            )
        if self._error is not None:
            return f"error · {self._error}"
        parts = [f"{len(self._items)} results ({self._total} total)"]
        if not self._query.strip():
            parts.append("recent")
        if self._type_filter:
            parts.append(f"type {self._type_filter}")
        if self._pending:
            parts.append("typing")
        return " · ".join(parts)

    # -- keyboard ----------------------------------------------------------

    def handle_key(self, key: str) -> bool:
        """Apply one key. Return whether the pane consumed it.

        ``key`` is either a logical name (``"enter"``, ``"escape"``,
        ``"backspace"``, ``"down"`` …) or a single printable character. A
        ``False`` return means the key is the container's to handle.
        """
        if self._mode == DETAIL_MODE:
            return self._detail_key(key)
        return self._list_key(key)

    def tick(self, now: float | None = None) -> bool:
        """Run the debounced search when it is due; return whether it ran."""
        if not self._pending:
            return False
        moment = self._clock() if now is None else now
        if moment < self._due_at:
            return False
        self._search()
        return True

    def _list_key(self, key: str) -> bool:
        if key == "/":
            self._editing = True
            return True
        if key == "escape":
            # Escape only means "stop typing" here; otherwise the container's
            # own Escape (leave the app) is what the user asked for.
            if self._editing:
                self._editing = False
                return True
            return False
        if key in ("backspace", "delete"):
            if not self._editing:
                return False
            if self._query:
                self._query = self._query[:-1]
                self._schedule()
            return True
        if self._editing and len(key) == 1 and key.isprintable():
            self._query += key
            self._schedule()
            return True
        if key in ("enter", "return"):
            if self._pending:
                self._search()
            self._open_selected()
            return True
        if key in ("j", "down", "n"):
            return self._move(1)
        if key in ("k", "up", "p"):
            return self._move(-1)
        if key in ("g", "home"):
            return self._move_to(0)
        if key in ("G", "end"):
            return self._move_to(len(self._items) - 1)
        if key == "r":
            self._search()
            return True
        if key == "t":
            self._cycle_type()
            return True
        return False

    def _detail_key(self, key: str) -> bool:
        if key in ("escape", "back", "left", "h"):
            self._back()
            return True
        if key == "r":
            if self._selected_id is not None:
                self._load_detail(self._selected_id)
            return True
        # Everything else — j/k included — belongs to the container, which
        # scrolls the long detail body.
        return False

    def _move(self, delta: int) -> bool:
        if self._items:
            self._cursor = max(0, min(len(self._items) - 1, self._cursor + delta))
        return True

    def _move_to(self, index: int) -> bool:
        if self._items:
            self._cursor = max(0, min(len(self._items) - 1, index))
        return True

    def _cycle_type(self) -> None:
        current = self._type_filter if self._type_filter in TYPE_ORDER else None
        index = TYPE_ORDER.index(current)
        self._type_filter = TYPE_ORDER[(index + 1) % len(TYPE_ORDER)]
        self._search()

    def _schedule(self) -> None:
        self._pending = True
        self._due_at = self._clock() + DEBOUNCE_SECONDS

    # -- fetching ----------------------------------------------------------

    def _api(self) -> Any:
        if self._client is None:
            # Imported here so opening the container is the only thing that
            # pays for httpx/config resolution, never `lucent-cli --help`.
            from lucent.cli.client import ApiClient
            from lucent.cli.config import resolve_config

            self._client = ApiClient(resolve_config())
        return self._client

    def _search(self) -> None:
        """Run the search for the current query; contain every failure."""
        self._pending = False
        key = (self._query, self._type_filter)
        try:
            api = self._api()
            params = _search_params(
                SimpleNamespace(limit=MAX_LIMIT, offset=0, type=self._type_filter),
                query=self._query.strip() or None,
            )
            payload = _payload_dict(api.get(SEARCH_PATH, params=params), "memory search")
            items, total, _offset, _limit, has_more = _page(payload)
        except Exception as exc:  # noqa: BLE001 — a dead endpoint is a pane state
            self._error = _reason(exc)
            self._items = []
            self._total = 0
            self._has_more = False
            self._cursor = 0
            return

        self._error = None
        self._items, self._total, self._has_more = items, total, has_more
        if self._loaded != key:
            self._cursor = 0
        else:
            # A manual refresh of the same query keeps the cursor where it was.
            self._cursor = max(0, min(self._cursor, len(items) - 1))
        self._loaded = key

    def _open_selected(self) -> None:
        if not self._items:
            return
        item = self._items[self._cursor]
        memory_id = str(item.get("id") or "")
        if not memory_id:
            return
        self._selected_id = memory_id
        self._selected_item = item
        self._detail = None
        self._detail_error = None
        self._editing = False
        self._mode = DETAIL_MODE
        self._load_detail(memory_id)

    def _load_detail(self, memory_id: str) -> None:
        try:
            api = self._api()
            self._detail = _payload_dict(
                api.get(f"{MEMORIES_PATH}/{memory_id}"), "memory"
            )
            self._detail_error = None
        except Exception as exc:  # noqa: BLE001 — the detail line reports it
            self._detail = None
            self._detail_error = _reason(exc)

    def _back(self) -> None:
        # Query, type filter and cursor are all left exactly as they were.
        self._mode = SEARCH_MODE
        self._selected_id = None
        self._selected_item = None
        self._detail = None
        self._detail_error = None

    # -- rendering: search -------------------------------------------------

    def _render_list(self, width: int) -> list[str]:
        lines: list[str] = []
        if self._error is not None:
            lines.append(_clip(f"  memory search failed: {self._error}", width))
            lines.append("")
        else:
            lines.extend(self._render_count(width))
            lines.append("")
            if not self._items:
                lines.extend(self._render_empty(width))
            else:
                lines.extend(self._render_rows(width))
        lines.append("")
        lines.append(_clip(QUERY_PROMPT + self._query + (CARET if self._editing else ""), width))
        return lines

    def _render_count(self, width: int) -> list[str]:
        count = len(self._items)
        noun = "result" if count == 1 else "results"
        text = f"  {count} {noun} ({self._total} total)"
        if not self._query.strip():
            text += " · recent"
        if self._type_filter:
            text += f" · type: {self._type_filter}"
        lines = [_clip(text, width)]
        if self._has_more or self._total > count:
            lines.append(
                _clip(
                    f"  server capped at {MAX_LIMIT} of {self._total} — "
                    "narrow the query or press t to filter by type",
                    width,
                )
            )
        return lines

    def _render_empty(self, width: int) -> list[str]:
        query = self._query.strip()
        if self._error is None and self._loaded is None:
            return [_clip("  (loading)", width)]
        if query:
            return [_clip(f"  No memories matched {query!r}.", width)]
        return [_clip("  No memories to show.", width)]

    def _render_rows(self, width: int) -> list[str]:
        total = len(self._items)
        start = 0
        if total > WINDOW_ROWS:
            start = max(0, self._cursor - WINDOW_ROWS // 2)
            start = min(start, total - WINDOW_ROWS)
        end = min(total, start + WINDOW_ROWS)

        lines: list[str] = []
        if start > 0:
            lines.append(_clip(f"  … {start} above", width))
        for index in range(start, end):
            lines.append(self._row_line(self._items[index], width, index == self._cursor))
        if end < total:
            lines.append(_clip(f"  … {total - end} below", width))
        return lines

    def _row_line(self, item: Mapping[str, Any], width: int, selected: bool) -> str:
        marker = "> " if selected else "  "
        memory_type = str(item.get("type") or "?")[:11]
        importance = _as_int(item.get("importance"))
        prefix = f"{marker}{memory_type:<11} {importance:>2}  "

        raw_tags = item.get("tags")
        tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
        tag_text = " ".join(f"#{tag}" for tag in tags[:3])

        content = str(item.get("content") or "")
        available = width - len(prefix)
        if available <= 0:
            return _clip(prefix.rstrip(), width)

        if tag_text and available >= 50:
            tag_width = min(30, available // 3)
            preview_width = available - tag_width - 2
            preview = _preview(content, preview_width)
            line = prefix + preview.ljust(preview_width) + "  " + tag_text
        else:
            # Too narrow for a tag column; the preview gets every spare column.
            line = prefix + _preview(content, available)
        return _clip(line, width)

    # -- rendering: detail -------------------------------------------------

    def _render_detail(self, width: int) -> list[str]:
        item: Mapping[str, Any] = self._detail or self._selected_item or {}
        memory_id = str(item.get("id") or self._selected_id or "?")
        lines = [_clip(f" {memory_id}", width), _clip(" Escape back", width), ""]

        if self._detail_error is not None:
            lines.append(_clip(f"  unavailable: {self._detail_error}", width))
            lines.append("")
            lines.append(_clip("  the list is still usable; press Escape", width))
            return lines

        lines.extend(self._field("type", item.get("type"), width))
        lines.extend(self._field("importance", item.get("importance"), width))
        lines.extend(self._field("username", item.get("username"), width))
        lines.extend(self._field("created", item.get("created_at"), width))
        lines.extend(self._field("updated", item.get("updated_at"), width))
        if item.get("lifecycle_stage"):
            lines.extend(self._field("lifecycle", item.get("lifecycle_stage"), width))

        raw_tags = item.get("tags")
        tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
        lines.extend(self._field("tags", ", ".join(tags) if tags else "(none)", width))

        related = item.get("related_memory_ids")
        related_ids = [str(rid) for rid in related] if isinstance(related, list) else []
        if related_ids:
            lines.append("  related")
            lines.extend(_clip(f"    - {rid}", width) for rid in related_ids)
        else:
            lines.extend(self._field("related", "(none)", width))

        metadata = item.get("metadata")
        if isinstance(metadata, Mapping) and metadata:
            rendered = json.dumps(dict(metadata), indent=2, ensure_ascii=False, sort_keys=True)
            lines.append("  metadata")
            lines.extend(_wrap_block(rendered, width, indent="    "))
        else:
            lines.extend(self._field("metadata", "(none)", width))

        lines.append("")
        lines.append("  content")
        lines.extend(_wrap_block(str(item.get("content") or ""), width))
        return lines

    def _field(self, name: str, value: Any, width: int) -> list[str]:
        text = "(none)" if value in (None, "") else str(value)
        return _wrap_block(f"{name:<12}{text}", width)
