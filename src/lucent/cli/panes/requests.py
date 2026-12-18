"""The Requests pane: what work exists, what it is doing, what it produced.

This pane answers the question the whole system exists to answer — "what did I
ask for, where is it, and what came out?" — in three levels:

``LIST``
    One row per request, newest first: title, status, age, and a compact task
    rollup (``4 done · 1 running · 0 failed``). ``f`` cycles the status filter
    through all / active / needs-you / failed. ``refresh_seconds`` is
    :data:`REFRESH_SECONDS` here and nowhere else: the list is a live view.
``DETAIL``
    One request: description, review/rework budget, computed task stats, and
    the whole task tree with each task's status and, when a task failed, its
    error. ``n``/``p`` move the task cursor; ``Enter`` opens the selected
    task's result.
``RESULT``
    One task's result text, wrapped to the terminal and left to the
    container's own scrolling. A failed task with no result shows its error
    instead, because an empty screen would read as "it produced nothing".

Escape walks back exactly one level — RESULT to DETAIL to LIST — and only a
LIST-level Escape is declined, which is what lets the container's own Escape
(leave ``browse``) still work.

Never a lie about output
------------------------
Result payloads can be very large, and a server may return an excerpt rather
than the whole text. When that happens the pane must say so *prominently*: a
banner above the text, a closing line after it, and ``TRUNCATED``/``OMITTED``
in the footer. The evidence it honours is, in order:

* the structured flags ``result_truncated`` / ``result_omitted`` plus
  ``result_chars`` / ``result_bytes`` / ``result_excerpt_chars``, and
* a truncation marker inside the returned text (``[truncated …]``,
  ``… output truncated …``, ``truncated — full output …``).

The marker scan is deliberately narrow — the tail of the text only — because
a result that merely *discusses* truncation is not itself truncated.

Reuse
-----
The wire format is not reimplemented here. List rows are read with
:func:`lucent.cli.commands.request._task_summary_from_list_row` and shown with
:func:`~lucent.cli.commands.request._format_task_summary`; the detail payload
is unwrapped by :func:`~lucent.cli.commands.request._payload_dict`; the rework
budget and task lookup come from
:func:`lucent.cli.commands.task._rework_budget` and
:func:`~lucent.cli.commands.task._find_task`. The pane only reads — creating,
cancelling and retrying stay in ``lucent-cli request …`` / ``lucent-cli task
…``, with their confirmation prompts.

Auto-refresh
------------
Only the LIST refreshes on a timer. A detail or result view is a page being
read; the container asks the *active* pane for its interval, so returning
``None`` outside the list stops the poll without any extra machinery.

Scroll is the container's, not the pane's: one offset per pane, shared by all
three levels. The pane preserves what it owns (the list cursor by request id,
the task cursor by task id); a scroll offset cannot be restored by a pane that
does not control it, so returning to a long result starts where the container
left the shared offset, clamped to the new body.
"""

from __future__ import annotations

import json
import re
import textwrap
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from lucent.cli.commands.request import (
    MAX_LIMIT,
    REQUESTS_PATH,
    _as_int,
    _format_task_summary,
    _payload_dict,
    _task_summary_from_list_row,
)
from lucent.cli.commands.task import _find_task, _rework_budget

#: The list is a live view; detail and result views are not.
REFRESH_SECONDS = 10.0

#: Read at most the server's maximum page. The server orders a page by
#: attention (approval, running) and then recency, not by the row's own
#: creation time, so ``LIST_LIMIT`` is also why the count line names the page.
LIST_LIMIT = MAX_LIMIT

#: Request rows drawn at once. Small enough that the count line and the
#: window markers stay on screen together on a 24-row terminal.
WINDOW_ROWS = 12

LIST_MODE = "list"
DETAIL_MODE = "detail"
RESULT_MODE = "result"

#: The status filter cycle, in the order ``f`` walks it. ``needs-you`` is the
#: review queue — the same pair of statuses ``GET /api/requests/review``
#: serves (``review`` and ``needs_rework``).
FILTER_ORDER: tuple[str, ...] = ("all", "active", "needs-you", "failed")

#: ``None`` means "send no status parameter". The API accepts a comma
#: separated list and turns it into ``status IN (…)``.
FILTER_STATUSES: dict[str, str | None] = {
    "all": None,
    "active": (
        "pending,planned,in_progress,review,needs_rework,rejection_processing"
    ),
    "needs-you": "review,needs_rework",
    "failed": "failed",
}

#: Long request statuses that would break the list's status column.
STATUS_LABELS = {"rejection_processing": "rejecting"}

CURSOR = "> "
INDENT = "  "

#: Only the tail of a result can carry a marker — that is where a cut is.
MARKER_WINDOW = 600

#: Deliberately narrow: conventional truncation markers, not the word
#: "truncated" anywhere. A result that discusses truncation is not truncated.
_TRUNCATION_MARKER = re.compile(
    r"(?:\[truncated|\[\.\.\.truncat|output truncated"
    r"|truncated\s+[—-]\s+full output|truncated at \d)",
    re.IGNORECASE,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _reason(exc: BaseException) -> str:
    """One short, single-line reason from an exception."""
    text = " ".join(str(exc).split())
    if not text:
        return type(exc).__name__
    return text if len(text) <= 120 else text[:119] + "…"


def _clip(line: str, width: int) -> str:
    """Fit a rendered line to *width* columns, mirroring the container's rule."""
    if width <= 0:
        return ""
    if len(line) <= width:
        return line
    cut = line[:width]
    if line[width] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip()


def _elide(value: Any, width: int) -> str:
    """Flatten to one line and truncate with an ellipsis, never mid-word."""
    text = " ".join(str(value or "").split()) or "(untitled)"
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    cut = text[: max(0, width - 1)].rstrip()
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


def _wrap_block(text: str, width: int, indent: str = INDENT) -> list[str]:
    """Reflow *text* to *width*, keeping every character.

    Whitespace is neither replaced nor dropped and long words are broken, so
    the wrapped form is the same text as the original. That is what lets the
    result view promise "wrapped" rather than "clipped": the container clips a
    line that overflows, and a clipped result line silently loses output.
    """
    usable = max(10, width - len(indent))
    wrapper = textwrap.TextWrapper(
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
        for part in wrapper.wrap(raw) or [""]:
            lines.append((indent + part).rstrip())
    return lines


def _parse_time(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp from the API, tolerating ``Z`` and naive."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _duration(seconds: float) -> str:
    """A compact, fixed-shape age: ``38s``, ``12m 04s``, ``2h 07m``, ``1d 04h``."""
    total = int(max(0.0, seconds))
    days, remainder = divmod(total, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}d {hours:02d}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _age(moment: Any, now: datetime) -> str:
    parsed = _parse_time(moment)
    return "—" if parsed is None else _duration((now - parsed).total_seconds())


def _status_text(value: Any) -> str:
    status = str(value or "?")
    return STATUS_LABELS.get(status, status)


def _number(value: Any) -> str:
    return f"{_as_int(value):,}"


def _flatten_tasks(tasks: Any, depth: int = 0) -> list[tuple[int, dict[str, Any]]]:
    """Depth-first task rows, with the nesting depth used for indentation."""
    rows: list[tuple[int, dict[str, Any]]] = []
    if not isinstance(tasks, list):
        return rows
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        item = dict(task)
        rows.append((depth, item))
        rows.extend(_flatten_tasks(item.get("sub_tasks"), depth + 1))
    return rows


def _newest_first(item: Mapping[str, Any]) -> tuple[datetime, str]:
    moment = _parse_time(item.get("created_at") or item.get("updated_at"))
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return (moment or floor, str(item.get("id") or ""))


class RequestsPane:
    """Browse durable work, drill into a request's task tree, read a result."""

    key = "requests"
    title = "Requests"

    def __init__(
        self,
        *,
        client: Any = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        #: Injected in tests (an :class:`ApiClient` over a mock transport).
        self._client = client
        self._now = now or _utcnow
        self._mode = LIST_MODE

        # LIST state
        self._filter_index = 0
        self._items: list[dict[str, Any]] = []
        self._total = 0
        self._has_more = False
        self._cursor = 0
        self._error: str | None = None

        # DETAIL state
        self._request_id: str | None = None
        self._detail: dict[str, Any] | None = None
        self._detail_error: str | None = None
        self._task_rows: list[tuple[int, dict[str, Any]]] = []
        self._task_cursor = 0
        self._task_id: str | None = None

        # RESULT wrapping is the expensive part of a long result; keep the
        # last (text, width) render and drop it whenever the detail reloads.
        self._wrap_cache: tuple[str, int, list[str]] | None = None

    # -- the pane contract -------------------------------------------------

    @property
    def refresh_seconds(self) -> float | None:
        """Live only in the list; a page being read must not shift."""
        return REFRESH_SECONDS if self._mode == LIST_MODE else None

    def load(self) -> None:
        """Fetch the current level. Failures become pane state, never raises."""
        if self._mode == LIST_MODE:
            self._load_list()
        else:
            self._load_detail(self._request_id)

    def render(self, width: int) -> list[str]:
        if self._mode == RESULT_MODE:
            return self._render_result(width)
        if self._mode == DETAIL_MODE:
            return self._render_detail(width)
        return self._render_list(width)

    def status(self) -> str:
        if self._mode == RESULT_MODE:
            task = self._current_task() or {}
            label = _status_text(task.get("status"))
            if task.get("result_omitted"):
                return f"result · {label} · OMITTED"
            if self._is_truncated(task):
                return f"result · {label} · TRUNCATED"
            return f"result · {label}"
        if self._mode == DETAIL_MODE:
            if self._detail_error is not None:
                return "detail · unavailable"
            failed = sum(
                1 for _, task in self._task_rows if str(task.get("status")) == "failed"
            )
            parts = [f"detail · {len(self._task_rows)} tasks"]
            if failed:
                parts.append(f"{failed} failed")
            return " · ".join(parts)
        if self._error is not None:
            return f"error · {self._error}"
        return (
            f"{len(self._items)} of {self._total} · "
            f"filter {FILTER_ORDER[self._filter_index]}"
        )

    # -- keyboard ----------------------------------------------------------

    def handle_key(self, key: str) -> bool:
        """Apply one key. Return whether the pane consumed it.

        A ``False`` return leaves the key to the container: that is how
        Escape exits from the list, and how ``j``/``k`` scroll a long detail
        or result body.
        """
        if self._mode == RESULT_MODE:
            return self._result_key(key)
        if self._mode == DETAIL_MODE:
            return self._detail_key(key)
        return self._list_key(key)

    def _list_key(self, key: str) -> bool:
        if key in ("j", "down"):
            return self._move(1)
        if key in ("k", "up"):
            return self._move(-1)
        if key in ("g", "home"):
            return self._move_to(0)
        if key in ("G", "end"):
            return self._move_to(len(self._items) - 1)
        if key in ("enter", "return"):
            self._open_detail()
            return True
        if key == "f":
            self._cycle_filter()
            return True
        # ``r`` is the container's own refresh: it calls ``load`` at the
        # current level and re-reads ``status``, which keeps the footer
        # accurate after a manual refresh.
        # Escape is the container's to decline or honour: the app exits.
        return False

    def _detail_key(self, key: str) -> bool:
        if key in ("escape", "backspace", "left", "h"):
            self._back_to_list()
            return True
        if key in ("n", "]"):
            return self._move_task(1)
        if key in ("p", "["):
            return self._move_task(-1)
        if key in ("enter", "return"):
            return self._open_result()
        # j/k/up/down/g/G scroll this body; r refreshes it through the
        # container, which also updates the footer.
        return False

    def _result_key(self, key: str) -> bool:
        if key in ("escape", "backspace", "left", "h"):
            self._back_to_detail()
            return True
        # Everything else — j/k scrolling and the container's r refresh —
        # belongs to the container.
        return False

    def _move(self, delta: int) -> bool:
        if self._items:
            self._cursor = max(0, min(len(self._items) - 1, self._cursor + delta))
        return True

    def _move_to(self, index: int) -> bool:
        if self._items:
            self._cursor = max(0, min(len(self._items) - 1, index))
        return True

    def _move_task(self, delta: int) -> bool:
        if not self._task_rows:
            return True
        self._task_cursor = max(
            0, min(len(self._task_rows) - 1, self._task_cursor + delta)
        )
        self._task_id = str(self._task_rows[self._task_cursor][1].get("id") or "") or None
        return True

    # -- transitions -------------------------------------------------------

    def _cycle_filter(self) -> None:
        self._filter_index = (self._filter_index + 1) % len(FILTER_ORDER)
        self._cursor = 0
        self._load_list()

    def _open_detail(self) -> None:
        if not self._items:
            return
        request_id = str(self._items[self._cursor].get("id") or "")
        if not request_id:
            return
        self._request_id = request_id
        self._mode = DETAIL_MODE
        self._detail = None
        self._detail_error = None
        self._task_rows = []
        self._task_cursor = 0
        self._task_id = None
        self._wrap_cache = None
        self._load_detail(request_id)

    def _open_result(self) -> bool:
        task = self._current_task()
        if task is None:
            return True
        self._task_id = str(task.get("id") or "") or None
        self._mode = RESULT_MODE
        return True

    def _back_to_detail(self) -> None:
        self._mode = DETAIL_MODE

    def _back_to_list(self) -> None:
        # The list's cursor and filter are left exactly as they were.
        self._mode = LIST_MODE
        self._detail = None
        self._detail_error = None
        self._task_rows = []
        self._task_cursor = 0
        self._task_id = None
        self._wrap_cache = None

    # -- fetching ----------------------------------------------------------

    def _api(self) -> Any:
        if self._client is None:
            # Imported here so opening the container is the only thing that
            # pays for httpx/config resolution, never `lucent-cli --help`.
            from lucent.cli.client import ApiClient
            from lucent.cli.config import resolve_config

            self._client = ApiClient(resolve_config())
        return self._client

    def _load_list(self) -> None:
        current_filter = FILTER_ORDER[self._filter_index]
        params: dict[str, Any] = {"limit": LIST_LIMIT, "offset": 0}
        status = FILTER_STATUSES.get(current_filter)
        if status:
            params["status"] = status

        previous = self._selected_request_id()
        try:
            payload = _payload_dict(
                self._api().get(REQUESTS_PATH, params=params), "request list"
            )
        except Exception as exc:  # noqa: BLE001 — a dead endpoint is a pane state
            self._error = _reason(exc)
            self._items = []
            self._total = 0
            self._has_more = False
            return

        raw_items = payload.get("items")
        items = (
            [dict(item) for item in raw_items if isinstance(item, Mapping)]
            if isinstance(raw_items, list)
            else []
        )
        # The server's own order is attention-first, then recency. The pane
        # promises newest first, so it sorts the page it was given; the count
        # line names the page rather than pretending it is the whole set.
        items.sort(key=_newest_first, reverse=True)

        self._error = None
        self._items = items
        self._total = _as_int(payload.get("total_count"), len(items))
        self._has_more = bool(payload.get("has_more"))
        if previous is not None:
            index = next(
                (
                    position
                    for position, item in enumerate(items)
                    if str(item.get("id")) == previous
                ),
                None,
            )
            self._cursor = (
                index if index is not None else min(self._cursor, max(0, len(items) - 1))
            )
        else:
            self._cursor = min(self._cursor, max(0, len(items) - 1))

    def _load_detail(self, request_id: str | None) -> None:
        if not request_id:
            self._detail_error = "no request selected"
            return
        try:
            payload = _payload_dict(
                self._api().get(f"{REQUESTS_PATH}/{request_id}"), "request"
            )
        except Exception as exc:  # noqa: BLE001 — the level reports its reason
            self._detail_error = _reason(exc)
            return

        self._detail = payload
        self._detail_error = None
        self._wrap_cache = None
        # The API nests the tree under ``task_tree``; ``tasks`` is the flat
        # list, and every entry in it also carries ``sub_tasks``. Walking the
        # tree avoids drawing every subtree twice.
        tree = payload.get("task_tree")
        source = tree if isinstance(tree, list) else payload.get("tasks")
        self._task_rows = _flatten_tasks(source)

        previous = self._task_id
        if previous is not None:
            index = next(
                (
                    position
                    for position, (_depth, task) in enumerate(self._task_rows)
                    if str(task.get("id")) == previous
                ),
                None,
            )
            if index is not None:
                self._task_cursor = index
            else:
                self._task_cursor = min(
                    self._task_cursor, max(0, len(self._task_rows) - 1)
                )
        else:
            # A person opening a request is usually looking for what broke.
            self._task_cursor = next(
                (
                    position
                    for position, (_depth, task) in enumerate(self._task_rows)
                    if str(task.get("status")) == "failed"
                ),
                0,
            )
        if self._task_rows:
            task_id = self._task_rows[self._task_cursor][1].get("id")
            self._task_id = str(task_id) if task_id else None
        else:
            self._task_id = None

    def _selected_request_id(self) -> str | None:
        if not self._items:
            return None
        request_id = self._items[self._cursor].get("id")
        return str(request_id) if request_id else None

    def _current_task(self) -> dict[str, Any] | None:
        if self._detail is not None and self._task_id is not None:
            found = _find_task(self._detail.get("tasks"), self._task_id)
            if found is not None:
                return found
            found = _find_task(self._detail.get("task_tree"), self._task_id)
            if found is not None:
                return found
        if self._task_rows and 0 <= self._task_cursor < len(self._task_rows):
            return self._task_rows[self._task_cursor][1]
        return None

    # -- rendering: list ---------------------------------------------------

    def _render_list(self, width: int) -> list[str]:
        if self._error is not None:
            return [
                _clip(f"  requests unavailable: {self._error}", width),
                _clip("  press r to retry", width),
                "",
            ]

        lines = [_clip(self._counts_line(), width)]
        if self._has_more and self._total > len(self._items):
            lines.append(
                _clip(
                    f"  showing {len(self._items)} of {self._total}; "
                    "press f to narrow the filter",
                    width,
                )
            )
        lines.append("")

        if not self._items:
            lines.append(_clip(self._empty_line(), width))
            return lines

        total = len(self._items)
        start = 0
        if total > WINDOW_ROWS:
            start = max(0, self._cursor - WINDOW_ROWS // 2)
            start = min(start, total - WINDOW_ROWS)
        end = min(total, start + WINDOW_ROWS)
        if start > 0:
            lines.append(_clip(f"  … {start} above", width))
        for index in range(start, end):
            lines.append(
                self._row_line(self._items[index], width, index == self._cursor)
            )
        if end < total:
            lines.append(_clip(f"  … {total - end} below", width))
        return lines

    def _counts_line(self) -> str:
        count = len(self._items)
        noun = "request" if count == 1 else "requests"
        text = f"  {count} {noun} · filter: {FILTER_ORDER[self._filter_index]}"
        if self._total > count:
            text += f" · {self._total} total"
        return text + " · newest first"

    def _empty_line(self) -> str:
        current = FILTER_ORDER[self._filter_index]
        if current == "all":
            return "  No requests yet."
        return f"  No requests matched filter: {current}."

    def _row_line(self, item: Mapping[str, Any], width: int, selected: bool) -> str:
        marker = CURSOR if selected else INDENT
        title = str(item.get("title") or "(untitled)")
        status = _status_text(item.get("status"))
        age = _age(item.get("created_at") or item.get("updated_at"), self._now())

        summary = _task_summary_from_list_row(item)
        rollup = (
            f"{_as_int(summary.get('completed'))} done · "
            f"{_as_int(summary.get('running'))} running · "
            f"{_as_int(summary.get('failed'))} failed"
        )
        pending = _as_int(summary.get("pending")) + _as_int(summary.get("planned"))
        if pending:
            rollup += f" · {pending} queued"

        tail = f"  {status:<13} {age:>8}  {rollup}"
        available = width - len(marker) - len(tail)
        if available < 20:
            # Too narrow for both the rollup and a readable title: the footer
            # still carries the filter, and an unreadable title is worse.
            tail = f"  {status:<13} {age:>8}"
            available = width - len(marker) - len(tail)
        if available < 8:
            return _clip(marker + status, width)
        return _clip(marker + _elide(title, available) + tail, width)

    # -- rendering: detail -------------------------------------------------

    def _render_detail(self, width: int) -> list[str]:
        request: Mapping[str, Any] = self._detail or {}
        request_id = str(request.get("id") or self._request_id or "?")
        lines = [
            _clip(f" {request_id}", width),
            *_wrap_block(str(request.get("title") or "(untitled request)"), width, " "),
            _clip(" Escape back · n/p select task · Enter opens the result · r reload", width),
            "",
        ]

        if self._detail_error is not None:
            lines.append(_clip(f"  unavailable: {self._detail_error}", width))
            lines.append("")
            lines.append(_clip("  the list is still usable; press Escape", width))
            return lines

        lines.append(_clip(f"  {'status':<12}{_status_text(request.get('status'))}", width))
        lines.append(_clip(f"  {'source':<12}{request.get('source') or '?'}", width))
        lines.append(_clip(f"  {'created':<12}{request.get('created_at') or '?'}", width))
        lines.append(_clip(f"  {'updated':<12}{request.get('updated_at') or '?'}", width))
        # No relative age here: it would repaint every second while the page
        # is being read. The list carries the age; the detail carries the
        # exact timestamps.

        if request.get("review_count") is not None or request.get("max_reviews") is not None:
            rework = _rework_budget(request)
            lines.append(
                _clip(
                    f"  {'rework':<12}{_as_int(rework.get('remaining'))} of "
                    f"{_as_int(rework.get('max_reviews'))} reviews remaining "
                    f"(used {_as_int(rework.get('reviews_used'))})",
                    width,
                )
            )

        stats = request.get("stats")
        if isinstance(stats, Mapping) and stats:
            lines.append(
                _clip(f"  {'stats':<12}{_format_task_summary(stats)}", width)
            )

        description = request.get("description")
        if description:
            lines.append("")
            lines.append("  description")
            lines.extend(_wrap_block(str(description), width))

        lines.append("")
        lines.append(
            _clip(
                f"  tasks ({len(self._task_rows)})  · n/p select · Enter opens the result",
                width,
            )
        )
        if not self._task_rows:
            lines.append(_clip("  (none yet)", width))
            return lines

        for index, (depth, task) in enumerate(self._task_rows):
            lines.append(self._task_row_line(task, depth, width, index == self._task_cursor))
            error = task.get("error")
            if error:
                lines.extend(
                    _wrap_block(f"error: {error}", width, INDENT + "  " * depth + "    ")
                )
        return lines

    def _task_row_line(
        self, task: Mapping[str, Any], depth: int, width: int, selected: bool
    ) -> str:
        marker = CURSOR if selected else INDENT
        indent = INDENT * depth
        status = _status_text(task.get("status"))
        task_id = str(task.get("id") or "?")
        suffix = " · result" if task.get("result") or task.get("result_structured") else ""
        prefix = f"{marker}{indent}{task_id[:8]:<8} {status:<12} "
        available = width - len(prefix) - len(suffix)
        title = _elide(task.get("title"), max(8, available))
        return _clip(prefix + title + suffix, width)

    # -- rendering: result -------------------------------------------------

    def _render_result(self, width: int) -> list[str]:
        task = self._current_task() or {}
        task_id = str(task.get("id") or self._task_id or "?")
        lines = [
            _clip(f" {task_id}", width),
            *_wrap_block(str(task.get("title") or "(untitled task)"), width, " "),
            _clip(
                f" {_status_text(task.get('status'))} · Escape back · "
                "r reload · j/k scroll",
                width,
            ),
            "",
        ]

        notice = self._truncation_notice(task, width)
        if notice:
            lines.extend(notice)
            lines.append("")

        body = task.get("result")
        structured = task.get("result_structured")
        summary = task.get("result_summary")

        if summary:
            lines.append("  summary")
            lines.extend(_wrap_block(str(summary), width))
            lines.append("")

        if body:
            lines.append("  output")
            lines.extend(self._wrapped_body(str(body), width))
        elif isinstance(structured, (Mapping, list)):
            lines.append("  output (structured)")
            lines.extend(
                _wrap_block(
                    json.dumps(structured, indent=2, ensure_ascii=False, sort_keys=True),
                    width,
                )
            )
        elif task.get("error"):
            lines.append("  error (the task has no result)")
            lines.extend(_wrap_block(str(task.get("error")), width))
        elif not summary and not (task.get("result_truncated") or task.get("result_omitted")):
            # A flagged result exists server-side even when no text arrived;
            # "no result recorded" there would contradict the banner above.
            lines.append(_clip("  (no result recorded)", width))

        if body and isinstance(structured, (Mapping, list)):
            lines.append("")
            lines.append("  structured")
            lines.extend(
                _wrap_block(
                    json.dumps(structured, indent=2, ensure_ascii=False, sort_keys=True),
                    width,
                )
            )

        if notice:
            lines.append("")
            lines.append(
                _clip(
                    "  -- end of the returned excerpt; the result continues --",
                    width,
                )
            )
        return lines

    def _wrapped_body(self, text: str, width: int) -> list[str]:
        if self._wrap_cache is not None:
            cached_text, cached_width, cached_lines = self._wrap_cache
            if cached_text == text and cached_width == width:
                return cached_lines
        lines = _wrap_block(text, width)
        self._wrap_cache = (text, width, lines)
        return lines

    # -- truncation --------------------------------------------------------

    def _is_truncated(self, task: Mapping[str, Any]) -> bool:
        if task.get("result_truncated") or task.get("result_omitted"):
            return True
        text = str(task.get("result") or "")
        return bool(text) and _TRUNCATION_MARKER.search(text[-MARKER_WINDOW:]) is not None

    def _truncation_notice(self, task: Mapping[str, Any], width: int) -> list[str]:
        """The banner a cut result must carry, or nothing when it is whole."""
        text = str(task.get("result") or "")
        marker_found = bool(text) and (
            _TRUNCATION_MARKER.search(text[-MARKER_WINDOW:]) is not None
        )
        if task.get("result_omitted"):
            byte_count = task.get("result_bytes")
            detail = (
                f" ({_number(byte_count)} bytes)" if byte_count is not None else ""
            )
            return [
                *_wrap_block(
                    "!! RESULT OMITTED — THIS IS NOT AN EMPTY RESULT", width, "  "
                ),
                *_wrap_block(
                    "The server left this result out of the response"
                    + detail
                    + ". The task did produce output; it is just not in this view.",
                    width,
                ),
            ]
        if task.get("result_truncated") or marker_found:
            shown = task.get("result_excerpt_chars")
            total = task.get("result_chars") or task.get("result_bytes")
            if shown is None and text:
                shown = len(text)
            if total is not None:
                counts = f"{_number(shown)} of {_number(total)} characters returned"
            elif shown is not None:
                counts = f"{_number(shown)} characters returned, and the text stops early"
            else:
                counts = "the returned text stops before the end of the output"
            return [
                *_wrap_block(
                    "!! RESULT TRUNCATED — THIS IS NOT THE END", width, "  "
                ),
                *_wrap_block(
                    "You are reading an excerpt. " + counts + ".",
                    width,
                ),
                *_wrap_block(
                    "This does not mean the task produced nothing; the rest was "
                    "not sent in this response.",
                    width,
                ),
            ]
        return []


__all__ = [
    "DETAIL_MODE",
    "FILTER_ORDER",
    "LIST_MODE",
    "REFRESH_SECONDS",
    "RESULT_MODE",
    "RequestsPane",
]
