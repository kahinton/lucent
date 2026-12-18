"""The Definitions pane: the pending-proposal review queue, read-only.

The web UI's ``/definitions`` page has a proposals tab that aggregates every
pending proposal by kind. This pane is the terminal counterpart:

``LIST``
    Pending proposals grouped under ``agents``, ``skills``, ``hooks``,
    ``mcp-servers`` and ``tools``, in that order. Each row carries the
    proposal's own name, status, description and ``proposal_reason`` so a
    reviewer can judge several without opening any of them. ``f`` is the
    single-key kind filter, cycling all / agents / skills / hooks /
    mcp-servers / tools.
``DETAIL``
    One proposal, whole: its header fields, the definition-specific fields
    the proposals payload carries, the description and proposal reason
    reflowed (never clipped), and the ``proposal_evidence`` document
    pretty-printed. The container scrolls it; Escape walks back.

``refresh_seconds`` is :data:`REFRESH_SECONDS` — ``None``. A review queue that
shifts under a reviewer is worse than one that is a minute stale, so this pane
refreshes only when the user presses ``r``.

Read-only by design
-------------------
Approving and rejecting are state changes and stay in ``lucent-cli definition
approve|reject …``, which names the kind and the id. This pane never posts.

Reuse and the detail source
---------------------------
The queue is ``GET /api/definitions/proposals``, called with the same
:class:`~lucent.cli.client.ApiClient` and unwrapped with
:func:`lucent.cli.commands.definition._payload_dict`; the payload keys, kind
labels, row helper and preview helper all come from
:mod:`lucent.cli.commands.definition`.

The detail state is rendered from the row the proposals payload already
returned, deliberately: it includes ``proposal_evidence`` and each kind's
own fields, and it is the one read that covers every kind. (MCP servers have
no per-id ``GET`` route, so a uniform "fetch the detail" would silently be
available for four kinds and missing for the fifth.) The pane therefore shows
exactly what the review queue gave it and never claims to be an editor.
"""

from __future__ import annotations

import json
import textwrap
from collections.abc import Mapping
from typing import Any

from lucent.cli.commands.definition import (
    PROPOSAL_KINDS,
    PROPOSALS_PATH,
    _as_int,
    _payload_dict,
    _preview,
)

#: Manual only: a review queue must not shift under a reviewer.
REFRESH_SECONDS: float | None = None

LIST_MODE = "list"
DETAIL_MODE = "detail"

#: ``all`` first, then every kind in the order the payload and the UI use.
FILTER_ORDER: tuple[str, ...] = ("all", *(label for _key, label in PROPOSAL_KINDS))

#: How much of a proposal's description and reason the list shows. The detail
#: state carries the whole text; this is a judgement aid, not a truncation of
#: the record.
PREVIEW_CHARS = 240

#: Proposal rows drawn at once. The list rows are multi-line summaries, so
#: this is deliberately small.
WINDOW_ROWS = 8

CURSOR = "> "
INDENT = "  "

#: Row keys the detail state renders explicitly; everything else the payload
#: carries is shown in the "definition" block.
_HANDLED_KEYS = frozenset(
    {
        "id",
        "name",
        "description",
        "status",
        "scope",
        "created_by",
        "created_at",
        "updated_at",
        "approved_by",
        "approved_at",
        "owner_approved_by",
        "owner_approved_at",
        "owner_user_id",
        "owner_group_id",
        "proposal_reason",
        "proposal_evidence",
    }
)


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
    text = " ".join(str(value or "").split()) or "(unnamed)"
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    cut = text[: max(0, width - 1)].rstrip()
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


def _wrap_block(text: str, width: int, indent: str = INDENT) -> list[str]:
    """Reflow *text* to *width*, keeping every character.

    Whitespace is neither replaced nor dropped and long words are broken, so
    a wrapped body is the same text as the original — which is what lets the
    detail state carry the complete description and evidence.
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


def _json_block(value: Any, width: int, indent: str = "    ") -> list[str]:
    """Pretty-print *value*, wrapped; a non-JSON value degrades to its text."""
    try:
        text = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    return _wrap_block(text, width, indent)


class DefinitionsPane:
    """Browse pending definition proposals and read one without leaving."""

    key = "definitions"
    title = "Definitions"
    refresh_seconds: float | None = REFRESH_SECONDS

    def __init__(self, *, client: Any = None) -> None:
        #: Injected in tests (an :class:`ApiClient` over a mock transport).
        self._client = client
        self._mode = LIST_MODE

        # LIST state
        self._filter_index = 0
        self._by_kind: dict[str, list[dict[str, Any]]] = {
            label: [] for _key, label in PROPOSAL_KINDS
        }
        self._entries: list[tuple[str, dict[str, Any]]] = []
        self._total = 0
        self._cursor = 0
        self._error: str | None = None

        # DETAIL state
        self._detail_id: str | None = None
        self._detail_kind: str | None = None
        self._detail: dict[str, Any] | None = None
        self._detail_error: str | None = None

    # -- the pane contract -------------------------------------------------

    def load(self) -> None:
        """Fetch the queue. Failures become pane state, never raises."""
        self._fetch()
        if self._mode == DETAIL_MODE and self._detail_id is not None:
            if self._error is not None:
                # An unreachable queue says nothing about whether the proposal
                # still exists; report the fetch failure, not a false absence.
                self._detail_error = self._error
            else:
                self._resolve_detail()

    def render(self, width: int) -> list[str]:
        if self._mode == DETAIL_MODE:
            return self._render_detail(width)
        return self._render_list(width)

    def status(self) -> str:
        if self._mode == DETAIL_MODE:
            if self._detail_error is not None:
                return "detail · unavailable"
            detail = self._detail or {}
            return (
                f"detail · {self._detail_kind or '?'} · "
                f"{detail.get('status') or '?'}"
            )
        if self._error is not None:
            return f"error · {self._error}"
        count = len(self._entries)
        noun = "proposal" if count == 1 else "proposals"
        return (
            f"{count} {noun} · kind: {FILTER_ORDER[self._filter_index]} · manual refresh"
        )

    # -- keyboard ----------------------------------------------------------

    def handle_key(self, key: str) -> bool:
        """Apply one key. Return whether the pane consumed it.

        A ``False`` return leaves the key to the container, which is how
        Escape exits from the list and how j/k scroll a long detail body.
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
            return self._move_to(len(self._entries) - 1)
        if key in ("enter", "return"):
            self._open_detail()
            return True
        if key == "f":
            self._cycle_filter()
            return True
        # r is the container's manual refresh; Escape is the container's exit.
        return False

    def _detail_key(self, key: str) -> bool:
        if key in ("escape", "backspace", "left", "h"):
            self._back_to_list()
            return True
        # j/k scrolling and the container's r refresh belong to the container.
        return False

    def _move(self, delta: int) -> bool:
        if self._entries:
            self._cursor = max(
                0, min(len(self._entries) - 1, self._cursor + delta)
            )
        return True

    def _move_to(self, index: int) -> bool:
        if self._entries:
            self._cursor = max(0, min(len(self._entries) - 1, index))
        return True

    # -- transitions -------------------------------------------------------

    def _cycle_filter(self) -> None:
        self._filter_index = (self._filter_index + 1) % len(FILTER_ORDER)
        self._cursor = 0
        self._rebuild_entries()

    def _open_detail(self) -> None:
        if not self._entries:
            return
        label, row = self._entries[self._cursor]
        definition_id = str(row.get("id") or "")
        if not definition_id:
            return
        self._detail_id = definition_id
        self._detail_kind = label
        self._detail = row
        self._detail_error = None
        self._mode = DETAIL_MODE

    def _back_to_list(self) -> None:
        # Filter and cursor are left exactly as they were.
        self._mode = LIST_MODE
        self._detail_id = None
        self._detail_kind = None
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

    def _fetch(self) -> None:
        try:
            payload = _payload_dict(
                self._api().get(PROPOSALS_PATH), "definition proposals"
            )
        except Exception as exc:  # noqa: BLE001 — a dead endpoint is a pane state
            self._error = _reason(exc)
            self._by_kind = {label: [] for _key, label in PROPOSAL_KINDS}
            self._entries = []
            self._total = 0
            return

        by_kind: dict[str, list[dict[str, Any]]] = {}
        for key, label in PROPOSAL_KINDS:
            raw_rows = payload.get(key)
            by_kind[label] = (
                [dict(row) for row in raw_rows if isinstance(row, Mapping)]
                if isinstance(raw_rows, list)
                else []
            )
        self._by_kind = by_kind
        self._error = None
        self._total = _as_int(
            payload.get("total"), sum(len(rows) for rows in by_kind.values())
        )
        self._rebuild_entries(preserve=True)

    def _rebuild_entries(self, *, preserve: bool = False) -> None:
        previous = self._selected_key() if preserve else None
        selected = FILTER_ORDER[self._filter_index]
        labels = (
            [label for _key, label in PROPOSAL_KINDS]
            if selected == "all"
            else [selected]
        )
        entries: list[tuple[str, dict[str, Any]]] = []
        for label in labels:
            entries.extend((label, row) for row in self._by_kind.get(label, []))
        self._entries = entries

        if previous is not None:
            index = next(
                (
                    position
                    for position, (label, row) in enumerate(entries)
                    if (label, str(row.get("id"))) == previous
                ),
                None,
            )
            if index is not None:
                self._cursor = index
                return
        self._cursor = min(self._cursor, max(0, len(entries) - 1))

    def _selected_key(self) -> tuple[str, str] | None:
        if not self._entries:
            return None
        label, row = self._entries[self._cursor]
        return (label, str(row.get("id")))

    def _resolve_detail(self) -> None:
        """Refresh the open proposal from the just-fetched queue."""
        for label, rows in self._by_kind.items():
            for row in rows:
                if str(row.get("id")) == self._detail_id:
                    self._detail_kind = label
                    self._detail = row
                    self._detail_error = None
                    return
        self._detail_error = "this proposal is no longer pending"
        # The last-known copy is kept and labelled, never silently swapped out.

    # -- rendering: list ---------------------------------------------------

    def _render_list(self, width: int) -> list[str]:
        if self._error is not None:
            return [
                _clip(f"  definition proposals unavailable: {self._error}", width),
                _clip("  press r to retry", width),
                "",
            ]

        selected = FILTER_ORDER[self._filter_index]
        lines = [_clip(self._counts_line(selected), width), ""]
        if not self._entries:
            lines.append(_clip(self._empty_line(selected), width))
            return lines

        total = len(self._entries)
        start = 0
        if total > WINDOW_ROWS:
            start = max(0, self._cursor - WINDOW_ROWS // 2)
            start = min(start, total - WINDOW_ROWS)
        end = min(total, start + WINDOW_ROWS)
        if start > 0:
            lines.append(_clip(f"  … {start} above", width))

        last_label: str | None = None
        for index in range(start, end):
            label, row = self._entries[index]
            if label != last_label:
                if last_label is not None:
                    lines.append("")
                lines.append(
                    _clip(
                        f"  {label} ({len(self._by_kind.get(label, []))})", width
                    )
                )
                last_label = label
            lines.extend(
                self._row_lines(row, width, selected=index == self._cursor)
            )
        if end < total:
            lines.append(_clip(f"  … {total - end} below", width))
        return lines

    def _counts_line(self, selected: str) -> str:
        count = len(self._entries)
        noun = "proposal" if count == 1 else "proposals"
        text = f"  {count} pending {noun} · kind: {selected}"
        if selected == "all" and self._total > count:
            text += f" · {self._total} reported"
        return text

    def _empty_line(self, selected: str) -> str:
        if selected == "all":
            return "  No pending definition proposals."
        return f"  No pending {selected} proposals."

    def _row_lines(
        self, row: Mapping[str, Any], width: int, *, selected: bool
    ) -> list[str]:
        marker = CURSOR if selected else INDENT
        name = str(row.get("name") or "(unnamed)")
        status = str(row.get("status") or "?")
        suffix = " · owner approved" if status == "owner_approved" else ""
        tail = f"  {status}{suffix}"
        available = width - len(marker) - len(tail)
        if available < 8:
            lines = [_clip(marker + status, width)]
        else:
            lines = [_clip(marker + _elide(name, available) + tail, width)]

        # The summary is the point of the list: a reviewer judges from here.
        description = _preview(row.get("description"), PREVIEW_CHARS)
        reason = _preview(row.get("proposal_reason"), PREVIEW_CHARS)
        if description:
            lines.extend(_wrap_block(description, width, "      "))
        if reason:
            lines.extend(_wrap_block("why: " + reason, width, "      "))
        evidence = row.get("proposal_evidence")
        if isinstance(evidence, Mapping) and evidence:
            noun = "key" if len(evidence) == 1 else "keys"
            lines.append(
                _clip(f"      evidence: {len(evidence)} {noun} · Enter opens", width)
            )
        return lines

    # -- rendering: detail -------------------------------------------------

    def _render_detail(self, width: int) -> list[str]:
        row: Mapping[str, Any] = self._detail or {}
        definition_id = str(row.get("id") or self._detail_id or "?")
        lines = [
            _clip(f" {definition_id}", width),
            *_wrap_block(
                str(row.get("name") or "(unnamed proposal)"), width, " "
            ),
            _clip(" Escape back · r reload · j/k scroll · read-only", width),
            "",
        ]

        if self._detail_error is not None:
            lines.append(_clip(f"  !! {self._detail_error}", width))
            lines.append(
                _clip(
                    "  showing the last-known copy below; press Escape for the queue",
                    width,
                )
            )
            lines.append("")

        lines.extend(self._field("kind", self._detail_kind, width))
        lines.extend(self._field("status", row.get("status"), width))
        lines.extend(self._field("scope", row.get("scope"), width))
        lines.extend(self._field("created by", row.get("created_by"), width))
        lines.extend(self._field("created", row.get("created_at"), width))
        lines.extend(self._field("updated", row.get("updated_at"), width))
        if row.get("approved_by") or row.get("approved_at"):
            lines.extend(self._field("approved by", row.get("approved_by"), width))
            lines.extend(self._field("approved", row.get("approved_at"), width))
        if row.get("owner_approved_by") or row.get("owner_approved_at"):
            lines.extend(
                self._field("owner ok by", row.get("owner_approved_by"), width)
            )
            lines.extend(
                self._field("owner ok", row.get("owner_approved_at"), width)
            )
        if row.get("owner_user_id"):
            lines.extend(self._field("owner user", row.get("owner_user_id"), width))
        if row.get("owner_group_id"):
            lines.extend(
                self._field("owner group", row.get("owner_group_id"), width)
            )

        lines.append("")
        lines.append("  description")
        description = row.get("description")
        if description:
            lines.extend(_wrap_block(str(description), width))
        else:
            lines.append(_clip("    (none)", width))

        lines.append("")
        lines.append("  proposal reason")
        reason = row.get("proposal_reason")
        if reason:
            lines.extend(_wrap_block(str(reason), width))
        else:
            lines.append(_clip("    (none)", width))

        definition = [
            (key, row[key])
            for key in sorted(row)
            if key not in _HANDLED_KEYS
            and row[key] not in (None, "", [], {})
        ]
        if definition:
            lines.append("")
            lines.append("  definition")
            for key, value in definition:
                lines.append(_clip(f"    {key}", width))
                if isinstance(value, (Mapping, list)):
                    lines.extend(_json_block(value, width, "      "))
                else:
                    lines.extend(_wrap_block(str(value), width, "      "))

        lines.append("")
        lines.append("  evidence")
        evidence = row.get("proposal_evidence")
        if isinstance(evidence, (Mapping, list)):
            lines.extend(_json_block(evidence, width))
        elif evidence:
            lines.extend(_wrap_block(str(evidence), width))
        else:
            lines.append(_clip("    (none)", width))
        return lines

    def _field(self, name: str, value: Any, width: int) -> list[str]:
        text = "(none)" if value in (None, "") else str(value)
        return _wrap_block(f"{name:<12}{text}", width)


__all__ = [
    "DETAIL_MODE",
    "FILTER_ORDER",
    "LIST_MODE",
    "PREVIEW_CHARS",
    "REFRESH_SECONDS",
    "DefinitionsPane",
]
