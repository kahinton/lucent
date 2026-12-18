"""The Handoffs pane: what Lucent is waiting on a person for.

A handoff is a human-in-the-loop thread. This pane answers two questions in
two levels:

``LIST``
    One row per handoff, in the server's own order (attention first, then
    recency): title, status, age, source, and a ``!`` plus ``needs response``
    when the thread is waiting on the user. ``f`` switches between the two
    filters — ``open`` (the server's default: resolved and dismissed hidden)
    and ``all``. ``refresh_seconds`` is :data:`REFRESH_SECONDS`; a waiting
    thread is a live thing.
``DETAIL``
    One handoff, whole: status, type, source, timestamps, the response prompt
    when one exists, every reference, and the complete message thread. Long
    bodies are reflowed, never clipped, and the container scrolls the result.
    Escape walks back to the list; a list-level Escape is declined, which is
    what lets the container's own Escape (leave ``browse``) still work.

Read-only by design
-------------------
Resolving is a state change and stays in ``lucent-cli handoff resolve``,
where it has a confirmation prompt. This pane never posts, patches, or
deletes; it only reads.

Reuse
-----
The wire format is not reimplemented here. The list is ``GET
/api/handoffs`` and the thread is ``GET /api/handoffs/{id}``, called with the
same :class:`~lucent.cli.client.ApiClient` and unwrapped with
:func:`lucent.cli.commands.handoff._payload_dict`; the path, page size,
``include_resolved`` spelling, and preview helper all come from
:mod:`lucent.cli.commands.handoff`. There is no second notion of a handoff.
"""

from __future__ import annotations

import textwrap
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from lucent.cli.commands.handoff import (
    HANDOFFS_PATH,
    MAX_LIMIT,
    _as_int,
    _payload_dict,
)

#: A waiting thread should surface while the user is still in the container.
REFRESH_SECONDS = 15.0

LIST_MODE = "list"
DETAIL_MODE = "detail"

#: ``open`` sends no filter (the server hides resolved and dismissed); ``all``
#: asks for them as well. ``f`` cycles this pair.
FILTER_ORDER: tuple[str, ...] = ("open", "all")
FILTER_PARAMS: dict[str, dict[str, Any]] = {
    "open": {},
    "all": {"include_resolved": "true"},
}

#: Handoff rows drawn at once. Small enough that the count line stays on a
#: 24-row terminal; the detail state is not windowed.
WINDOW_ROWS = 12

CURSOR = "> "
INDENT = "  "
NEEDS_MARK = "!"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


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
    the wrapped form carries the same text as the original. That is what lets
    the thread promise "complete" while still fitting the terminal.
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


class HandoffsPane:
    """Browse pending handoff threads and read one without leaving the pane."""

    key = "handoffs"
    title = "Handoffs"
    refresh_seconds: float | None = REFRESH_SECONDS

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
        self._handoff_id: str | None = None
        self._selected_item: dict[str, Any] | None = None
        self._detail: dict[str, Any] | None = None
        self._detail_error: str | None = None

    # -- the pane contract -------------------------------------------------

    def load(self) -> None:
        """Fetch the current level. Failures become pane state, never raises."""
        if self._mode == DETAIL_MODE and self._handoff_id is not None:
            self._load_detail(self._handoff_id)
            return
        self._load_list()

    def render(self, width: int) -> list[str]:
        if self._mode == DETAIL_MODE:
            return self._render_detail(width)
        return self._render_list(width)

    def status(self) -> str:
        if self._mode == DETAIL_MODE:
            if self._detail_error is not None:
                return "detail · unavailable"
            detail = self._detail or {}
            messages = detail.get("messages")
            count = (
                len(messages)
                if isinstance(messages, list)
                else _as_int(detail.get("message_count"))
            )
            noun = "message" if count == 1 else "messages"
            return f"detail · {detail.get('status') or '?'} · {count} {noun}"
        if self._error is not None:
            return f"error · {self._error}"
        count = len(self._items)
        noun = "handoff" if count == 1 else "handoffs"
        return f"{count} {noun} · filter {FILTER_ORDER[self._filter_index]}"

    # -- keyboard ----------------------------------------------------------

    def handle_key(self, key: str) -> bool:
        """Apply one key. Return whether the pane consumed it.

        A ``False`` return leaves the key to the container, which is how
        Escape exits from the list and how j/k scroll a long thread.
        """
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
        # ``r`` is the container's: it calls ``load`` at the current level and
        # re-reads ``status``. Escape is the container's to decline or honour.
        return False

    def _detail_key(self, key: str) -> bool:
        if key in ("escape", "backspace", "left", "h"):
            self._back_to_list()
            return True
        # j/k scrolling and the container's r refresh belong to the container.
        return False

    def _move(self, delta: int) -> bool:
        if self._items:
            self._cursor = max(0, min(len(self._items) - 1, self._cursor + delta))
        return True

    def _move_to(self, index: int) -> bool:
        if self._items:
            self._cursor = max(0, min(len(self._items) - 1, index))
        return True

    # -- transitions -------------------------------------------------------

    def _cycle_filter(self) -> None:
        self._filter_index = (self._filter_index + 1) % len(FILTER_ORDER)
        self._cursor = 0
        self._load_list()

    def _open_detail(self) -> None:
        if not self._items:
            return
        handoff_id = str(self._items[self._cursor].get("id") or "")
        if not handoff_id:
            return
        self._handoff_id = handoff_id
        self._selected_item = self._items[self._cursor]
        self._mode = DETAIL_MODE
        self._detail = None
        self._detail_error = None
        self._load_detail(handoff_id)

    def _back_to_list(self) -> None:
        # Filter and cursor are left exactly as they were.
        self._mode = LIST_MODE
        self._handoff_id = None
        self._selected_item = None
        self._detail = None
        self._detail_error = None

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
        params: dict[str, Any] = {"limit": MAX_LIMIT, "offset": 0}
        params.update(FILTER_PARAMS[current_filter])

        previous = self._selected_id()
        try:
            payload = _payload_dict(
                self._api().get(HANDOFFS_PATH, params=params), "handoff list"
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
        # The server orders attention-first, then recency; the pane keeps that
        # order rather than imposing a second opinion about what matters.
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
                index
                if index is not None
                else min(self._cursor, max(0, len(items) - 1))
            )
        else:
            self._cursor = min(self._cursor, max(0, len(items) - 1))

    def _load_detail(self, handoff_id: str) -> None:
        try:
            self._detail = _payload_dict(
                self._api().get(f"{HANDOFFS_PATH}/{handoff_id}"), "handoff"
            )
            self._detail_error = None
        except Exception as exc:  # noqa: BLE001 — the level reports its reason
            self._detail = None
            self._detail_error = _reason(exc)

    def _selected_id(self) -> str | None:
        if not self._items:
            return None
        handoff_id = self._items[self._cursor].get("id")
        return str(handoff_id) if handoff_id else None

    # -- rendering: list ---------------------------------------------------

    def _render_list(self, width: int) -> list[str]:
        if self._error is not None:
            return [
                _clip(f"  handoffs unavailable: {self._error}", width),
                _clip("  press r to retry", width),
                "",
            ]

        lines = [_clip(self._counts_line(), width)]
        if self._total > len(self._items):
            lines.append(
                _clip(
                    f"  showing {len(self._items)} of {self._total} — "
                    "f switches open/all",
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
        noun = "handoff" if count == 1 else "handoffs"
        current = FILTER_ORDER[self._filter_index]
        text = f"  {count} {noun} · filter: {current}"
        if self._total > count:
            text += f" · {self._total} total"
        return text + " · attention first"

    def _empty_line(self) -> str:
        if FILTER_ORDER[self._filter_index] == "open":
            return "  No open handoffs."
        return "  No handoffs to show."

    def _row_line(self, item: Mapping[str, Any], width: int, selected: bool) -> str:
        marker = CURSOR if selected else INDENT
        needs = bool(item.get("needs_response"))
        status = f"{NEEDS_MARK if needs else ' '}{item.get('status') or '?'}"
        age = _age(item.get("created_at") or item.get("updated_at"), self._now())
        source = str(item.get("source") or "?")

        tail = f"  {status:<16} {age:>8}  {source:<8}"
        if needs:
            tail += "  needs response"
        available = width - len(marker) - len(tail)
        if available < 24:
            # The exclamation already carries "needs response" in the status
            # column; drop the verbose tail before the title becomes unreadable.
            tail = f"  {status:<16} {age:>8}"
            available = width - len(marker) - len(tail)
        if available < 8:
            return _clip(marker + status, width)
        return _clip(marker + _elide(item.get("title"), available) + tail, width)

    # -- rendering: detail -------------------------------------------------

    def _render_detail(self, width: int) -> list[str]:
        handoff: Mapping[str, Any] = self._detail or self._selected_item or {}
        handoff_id = str(handoff.get("id") or self._handoff_id or "?")
        lines = [
            _clip(f" {handoff_id}", width),
            *_wrap_block(
                str(handoff.get("title") or "(untitled handoff)"), width, " "
            ),
            _clip(
                " Escape back · r reload · j/k scroll · read-only", width
            ),
            "",
        ]

        if self._detail_error is not None:
            lines.append(_clip(f"  unavailable: {self._detail_error}", width))
            lines.append("")
            lines.append(_clip("  the list is still usable; press Escape", width))
            return lines

        lines.extend(self._field("status", handoff.get("status"), width))
        lines.extend(self._field("type", handoff.get("interaction_type"), width))
        lines.extend(self._field("source", handoff.get("source"), width))
        lines.extend(self._field("created", handoff.get("created_at"), width))
        lines.extend(self._field("updated", handoff.get("updated_at"), width))
        if handoff.get("resolved_at"):
            lines.extend(self._field("resolved", handoff.get("resolved_at"), width))
        if handoff.get("requires_response"):
            lines.extend(self._field("requires", "a response", width))
        if handoff.get("response_prompt"):
            lines.append("  prompt")
            lines.extend(_wrap_block(str(handoff.get("response_prompt")), width))

        references = handoff.get("references")
        ref_rows = (
            [dict(ref) for ref in references if isinstance(ref, Mapping)]
            if isinstance(references, list)
            else []
        )
        lines.append("")
        lines.append(_clip(f"  references ({len(ref_rows)})", width))
        if not ref_rows:
            lines.append(_clip("    (none)", width))
        for ref in ref_rows:
            label = ref.get("label") or ref.get("reference_type") or "reference"
            lines.extend(_wrap_block(str(label), width, "    - "))
            meta = str(ref.get("reference_type") or "reference")
            if ref.get("reference_id"):
                meta += f"  {ref.get('reference_id')}"
            if ref.get("url"):
                meta += f"  {ref.get('url')}"
            lines.extend(_wrap_block(meta, width, "      "))

        messages = handoff.get("messages")
        message_rows = (
            [dict(message) for message in messages if isinstance(message, Mapping)]
            if isinstance(messages, list)
            else []
        )
        body = handoff.get("body")
        first_body = str(message_rows[0].get("body") or "") if message_rows else ""
        # The detail payload carries both the opening body and the thread; the
        # thread's first message is normally the same text. Show the body only
        # when it would otherwise be invisible.
        if body and (
            not message_rows or str(body).strip() != first_body.strip()
        ):
            lines.append("")
            lines.append("  body")
            lines.extend(_wrap_block(str(body), width))

        lines.append("")
        count = len(message_rows)
        noun = "message" if count == 1 else "messages"
        lines.append(_clip(f"  thread ({count} {noun})", width))
        if not message_rows:
            lines.append(_clip("    (no messages)", width))
        for message in message_rows:
            header = (
                f"  [{message.get('created_at') or '?'}] "
                f"{message.get('sender_type') or '?'}"
            )
            lines.append(_clip(header, width))
            lines.extend(
                _wrap_block(str(message.get("body") or ""), width, "    ")
            )
            lines.append("")
        return lines

    def _field(self, name: str, value: Any, width: int) -> list[str]:
        text = "(none)" if value in (None, "") else str(value)
        return _wrap_block(f"{name:<12}{text}", width)


__all__ = [
    "DETAIL_MODE",
    "FILTER_ORDER",
    "FILTER_PARAMS",
    "LIST_MODE",
    "REFRESH_SECONDS",
    "HandoffsPane",
]
