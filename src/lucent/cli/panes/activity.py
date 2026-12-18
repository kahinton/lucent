"""The Activity pane: what is running now, and what needs a human.

This is the first *real* pane in :mod:`lucent.cli.browse`. It answers one
question — "what is the system doing, and where is it waiting on me?" — in
five fixed sections, in this order:

``RUNNING``
    Tasks whose latest lifecycle event is a claim or a start. The task event
    feed carries ``request_title``, ``task_title`` and the claim timestamp, so
    this needs no per-request fan-out. (There is no org-wide list of task rows
    in the REST surface the CLI scope admits; the event feed is the one read
    that names running tasks directly.)
``QUEUED``
    The ``pending``/``planned`` backlog, oldest first, with how long each row
    has waited.
``NEEDS YOU``
    Requests parked at the approval gate, pending definition proposals, and
    unresolved (``status=open``) handoffs.
``SCHEDULER``
    Active workflow count and the next fire times.
``RECENTLY FINISHED``
    The last few completed or failed tasks.

Data comes from two places. The background sources — scheduler summary, queue
backlog, definition proposals — are fetched by
:func:`lucent.cli.commands.activity._gather_background` and normalised by
:func:`~lucent.cli.commands.activity._background_payload`; this module imports
and reuses both rather than repeating those HTTP calls. The reads activity does
not share — the task event feed, the open-handoff count, and the schedule list
— are the only additional requests, each issued once per refresh.

Failure containment is per section: a dead endpoint renders
``unavailable: <reason>`` under that section's heading while every other
section keeps rendering. The client can only fail before the first fetch, in
which case every heading still renders with the shared reason.

The pane protocol has no style channel — ``render`` returns plain strings and
the container draws them verbatim — so an empty section is the plain
placeholder ``(none)``. No ANSI is ever emitted, which also satisfies
``NO_COLOR`` by construction: the pane never writes to a terminal, it only
returns lines for the container to draw.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from lucent.cli.commands.activity import (
    _as_int,
    _background_payload,
    _gather_background,
)

#: Refresh with the rest of the container; live work changes constantly.
REFRESH_SECONDS = 5.0

#: Org-wide task feed (the only read that carries ``request_title`` +
#: ``task_title`` + claim time in one response). 200 events is a wide enough
#: window that a running task's claim is still visible during a busy cycle.
EVENTS_PATH = "/api/requests/events"
EVENTS_LIMIT = 200

#: Open handoffs. Only the pagination metadata matters: ``total_count`` is the
#: authoritative number of rows, so the request asks for the smallest page.
#: ``len(items)`` would report the page size, not the backlog.
HANDOFFS_PATH = "/api/handoffs"
HANDOFFS_LIMIT = 1

#: Workflow list; the repository orders active rows first, soonest fire first.
SCHEDULES_PATH = "/api/schedules"

#: Row caps. The counts in the headings cover everything; the rows are a scan.
RUNNING_ROWS = 6
QUEUED_ROWS = 6
APPROVAL_ROWS = 3
SCHEDULE_ROWS = 4
FINISHED_ROWS = 5

HEADINGS = ("RUNNING", "QUEUED", "NEEDS YOU", "SCHEDULER", "RECENTLY FINISHED")

#: ``task_events`` rows that mean "this task is live".
_START_EVENTS = frozenset({"claimed", "running", "remote_started", "agent_dispatched"})
#: Every event that returns a task to not-live. Anything else — tool calls,
#: output, heartbeats — leaves the running state unchanged.
_END_EVENTS = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "cancelled_by_user",
        "short_circuited",
        "needs_review",
        "remote_finished",
        "released",
        "start_failed",
        "retried",
        "rework_queued",
    }
)

#: Completed/failed events are the "finished" ledger for the last section.
_FINISHED_EVENTS = frozenset({"completed", "failed"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _reason(exc: BaseException) -> str:
    """One short, single-line reason from an exception."""
    text = " ".join(str(exc).split())
    if not text:
        return type(exc).__name__
    return text if len(text) <= 120 else text[:119] + "…"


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


def _since(moment: datetime | None, now: datetime) -> str:
    return "—" if moment is None else _duration((now - moment).total_seconds())


def _until(moment: datetime | None, now: datetime) -> str:
    if moment is None:
        return "no next run"
    delta = (moment - now).total_seconds()
    return "due" if delta <= 0 else f"in {_duration(delta)}"


def _elide(value: Any, width: int) -> str:
    """Flatten to one line and truncate with an ellipsis, never mid-word."""
    text = " ".join(str(value or "").split()) or "(untitled)"
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    cut = text[: max(0, width - 1)].rstrip()
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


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


@dataclass
class _Section:
    """One heading plus its body, and the failure that replaced the body."""

    heading: str
    count: int | None = None
    rows: list[str] = field(default_factory=list)
    error: str | None = None
    #: Appended to the heading count when it is a lower bound (a truncated
    #: scan), so the heading never presents one as an exact total.
    suffix: str = ""

    def render(self) -> list[str]:
        title = (
            self.heading
            if self.count is None
            else f"{self.heading}  {self.count}{self.suffix}"
        )
        if self.error is not None:
            return [title, f"  unavailable: {self.error}", ""]
        if not self.rows:
            return [title, "  (none)", ""]
        return [title, *self.rows, ""]


class ActivityPane:
    """Live view of running work, the backlog, and what needs a human."""

    key = "activity"
    title = "Activity"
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
        self._sections: list[_Section] = []
        self._counts: dict[str, int | None] = {}
        self._partial = False

    # -- the pane contract -------------------------------------------------

    def load(self) -> None:
        """Fetch every section independently; never raise for one failure."""
        self._partial = False
        self._counts = {}
        try:
            api = self._api()
        except Exception as exc:  # noqa: BLE001 — config failure is a pane state
            reason = _reason(exc)
            self._sections = [_Section(heading, error=reason) for heading in HEADINGS]
            self._partial = True
            return

        # One call per endpoint, shared by the sections that read it. The
        # background fetch contains its own per-endpoint failures, so a missing
        # key is reported as "no data" rather than the original exception.
        try:
            background_raw = _gather_background(api)
        except Exception:  # noqa: BLE001 — defensive; the helper already contains
            background_raw = {}
        background = _background_payload(background_raw) or {}

        events, events_error = self._fetch_list(api, EVENTS_PATH, {"limit": EVENTS_LIMIT})
        handoffs, handoffs_error = self._fetch_dict(
            api, HANDOFFS_PATH, {"status": "open", "limit": HANDOFFS_LIMIT}
        )
        schedules, schedules_error = self._fetch_dict(api, SCHEDULES_PATH)

        builders = (
            lambda: self._running_section(events, events_error),
            lambda: self._queued_section(background_raw),
            lambda: self._needs_you_section(
                background_raw, background, handoffs, handoffs_error
            ),
            lambda: self._scheduler_section(background, schedules, schedules_error),
            lambda: self._finished_section(events, events_error),
        )
        self._sections = []
        for heading, build in zip(HEADINGS, builders, strict=True):
            try:
                self._sections.append(build())
            except Exception as exc:  # noqa: BLE001 — one section never blanks the pane
                self._sections.append(_Section(heading, error=_reason(exc)))
                self._partial = True

    def render(self, width: int) -> list[str]:
        lines: list[str] = []
        for section in self._sections:
            lines.extend(section.render())
        return [_clip(line, width) for line in lines]

    def status(self) -> str:
        parts: list[str] = []
        for word, key in (
            ("running", "running"),
            ("queued", "queued"),
            ("need you", "needs"),
            ("schedules active", "schedules"),
        ):
            value = self._counts.get(key)
            if value is not None:
                parts.append(f"{value} {word}")
        if not parts:
            return "unavailable"
        return ("partial · " if self._partial else "") + " · ".join(parts)

    # -- construction ------------------------------------------------------

    def _api(self) -> Any:
        if self._client is None:
            # Imported here so opening the container is the only thing that
            # pays for httpx/config resolution, never `lucent-cli --help`.
            from lucent.cli.client import ApiClient
            from lucent.cli.config import resolve_config

            self._client = ApiClient(resolve_config())
        return self._client

    # -- fetches with a visible reason -------------------------------------

    def _fetch_list(
        self, api: Any, path: str, params: Mapping[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        try:
            payload = api.get(path, params=params) if params is not None else api.get(path)
        except Exception as exc:  # noqa: BLE001 — the section reports its reason
            return None, _reason(exc)
        if not isinstance(payload, list):
            return None, "the server returned an unexpected shape (expected a list)"
        return [dict(item) for item in payload if isinstance(item, Mapping)], None

    def _fetch_dict(
        self, api: Any, path: str, params: Mapping[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str | None]:
        try:
            payload = api.get(path, params=params) if params is not None else api.get(path)
        except Exception as exc:  # noqa: BLE001 — the section reports its reason
            return None, _reason(exc)
        if not isinstance(payload, Mapping):
            return None, "the server returned an unexpected shape (expected an object)"
        return dict(payload), None

    # -- sections ----------------------------------------------------------

    def _running_section(self, events: list[dict[str, Any]] | None, error: str | None) -> _Section:
        if error is not None:
            self._counts["running"] = None
            self._partial = True
            return _Section("RUNNING", error=error)

        running = _running_tasks(events or [])
        now = self._now()
        rows = [
            f"  {_since(task['claimed_at'], now):>8}  "
            f"{_elide(task['task_title'], 52)}  · {_elide(task['request_title'], 40)}"
            for task in running[:RUNNING_ROWS]
        ]
        if len(running) > RUNNING_ROWS:
            rows.append(f"  … {len(running) - RUNNING_ROWS} more")
        self._counts["running"] = len(running)
        return _Section("RUNNING", len(running), rows)

    def _queued_section(self, background_raw: Mapping[str, Any]) -> _Section:
        queue = background_raw.get("queue")
        if not isinstance(queue, Mapping):
            self._counts["queued"] = None
            self._partial = True
            return _Section("QUEUED", error="the queue endpoint returned no data")

        raw_items = queue.get("items")
        items = (
            [dict(item) for item in raw_items if isinstance(item, Mapping)]
            if isinstance(raw_items, list)
            else []
        )
        total = _as_int(queue.get("total_count"), len(items))
        now = self._now()
        rows = [
            f"  {_since(_parse_time(item.get('created_at')), now):>8}  "
            f"{_elide(item.get('title'), 52)}  · {_elide(item.get('request_title'), 40)}"
            for item in items[:QUEUED_ROWS]
        ]
        if total > len(items[:QUEUED_ROWS]):
            rows.append(f"  … {total - len(items[:QUEUED_ROWS])} more queued")
        self._counts["queued"] = total
        return _Section("QUEUED", total, rows)

    def _needs_you_section(
        self,
        background_raw: Mapping[str, Any],
        background: Mapping[str, Any],
        handoffs: Mapping[str, Any] | None,
        handoffs_error: str | None,
    ) -> _Section:
        approvals: int | None = None
        approval_scope = ""
        approval_rows: list[str] = []
        queue = background_raw.get("queue")
        backlog = background.get("backlog")
        truncated = False
        if isinstance(queue, Mapping) and isinstance(backlog, Mapping):
            raw_approvals = backlog.get("pending_request_approvals")
            approvals = _as_int(raw_approvals) if raw_approvals is not None else None
            # This scan is the only approval signal a ``cli``-scoped key can
            # read: the server's gate count (``count_pending_approvals``, the
            # one behind the web badge) is not on an allowlisted route. Say it
            # is a scan rather than passing it off as the authoritative total.
            truncated = bool(backlog.get("approvals_truncated"))
            if truncated:
                approval_scope = (
                    f"+  (scanned {_as_int(backlog.get('approvals_scanned'))} of "
                    f"{_as_int(backlog.get('queued_tasks'))} queued rows; "
                    "count not exposed)"
                )
            else:
                approval_scope = "  (queued rows; count not exposed)"
            items = queue.get("items")
            titles = [
                item.get("request_title") or item.get("title")
                for item in (items if isinstance(items, list) else [])
                if isinstance(item, Mapping)
                and item.get("request_approval_status") == "pending_approval"
            ]
            approval_rows = [f"      · {_elide(title, 68)}" for title in titles[:APPROVAL_ROWS]]

        proposals = background.get("proposals")
        proposal_count = _as_int(proposals.get("total")) if isinstance(proposals, Mapping) else None
        by_kind = proposals.get("by_kind") if isinstance(proposals, Mapping) else None
        handoff_count: int | None = None
        if handoffs_error is None and handoffs is not None:
            # ``total_count`` is the authoritative backlog size; the page we
            # asked for is deliberately one row. A payload without it is a
            # shape failure, never a zero.
            total = handoffs.get("total_count")
            if isinstance(total, int) and not isinstance(total, bool):
                handoff_count = total
            else:
                handoffs_error = "the handoffs endpoint returned no total_count"

        available = [
            value for value in (approvals, proposal_count, handoff_count) if value is not None
        ]
        if not available:
            self._counts["needs"] = None
            self._partial = True
            return _Section("NEEDS YOU", error="no attention source returned data")

        total = sum(available)
        if total == 0 and len(available) == 3:
            # Nothing to do: the placeholder is the whole section, and the
            # three zero counts would be noise rather than information.
            self._counts["needs"] = 0
            return _Section("NEEDS YOU", 0, [], suffix="+" if truncated else "")
        if len(available) != 3:
            self._partial = True

        rows: list[str] = []
        if approvals is None:
            rows.append("  request approvals      unavailable")
        else:
            rows.append(f"  request approvals      {approvals}{approval_scope}")
            rows.extend(approval_rows)
        if proposal_count is None:
            rows.append("  definition proposals   unavailable")
        else:
            kinds = " · ".join(
                f"{label} {_as_int((by_kind or {}).get(key))}"
                for key, label in (
                    ("agents", "agents"),
                    ("skills", "skills"),
                    ("hooks", "hooks"),
                    ("mcp_servers", "mcp-servers"),
                    ("tools", "tools"),
                )
                if _as_int((by_kind or {}).get(key))
            )
            suffix = f"  ({kinds})" if kinds else ""
            rows.append(f"  definition proposals   {proposal_count}{suffix}")
        if handoff_count is None:
            rows.append("  open handoffs          unavailable")
        else:
            rows.append(f"  open handoffs          {handoff_count}")

        self._counts["needs"] = total
        return _Section("NEEDS YOU", total, rows, suffix="+" if truncated else "")

    def _scheduler_section(
        self,
        background: Mapping[str, Any],
        schedules: Mapping[str, Any] | None,
        schedules_error: str | None,
    ) -> _Section:
        summary = background.get("scheduler")
        summary = summary if isinstance(summary, Mapping) else None
        items = []
        if isinstance(schedules, Mapping) and isinstance(schedules.get("items"), list):
            items = [dict(item) for item in schedules["items"] if isinstance(item, Mapping)]

        if summary is None and schedules_error is not None:
            self._counts["schedules"] = None
            self._partial = True
            return _Section("SCHEDULER", error=schedules_error)

        active = _as_int(summary.get("active")) if summary is not None else None
        if active is None:
            active = sum(
                1 for item in items if item.get("enabled") and item.get("status") == "active"
            )

        rows: list[str] = []
        if summary is not None:
            rows.append(
                f"  active {_as_int(summary.get('active'))} · "
                f"due now {_as_int(summary.get('due_now'))} · "
                f"paused {_as_int(summary.get('paused'))}"
            )
        if schedules_error is not None:
            self._partial = True
            rows.append(f"  next fire times unavailable: {schedules_error}")
        else:
            now = self._now()
            upcoming = [
                item for item in items if item.get("enabled") and item.get("status") == "active"
            ]
            for item in upcoming[:SCHEDULE_ROWS]:
                rows.append(
                    f"  {_until(_parse_time(item.get('next_run_at')), now):<10}  "
                    f"{_elide(item.get('title'), 64)}"
                )
            if not upcoming:
                rows.append("  next fire times  (none)")

        self._counts["schedules"] = active
        return _Section("SCHEDULER", active, rows)

    def _finished_section(self, events: list[dict[str, Any]] | None, error: str | None) -> _Section:
        if error is not None:
            self._counts["finished"] = None
            self._partial = True
            return _Section("RECENTLY FINISHED", error=error)

        finished = _finished_tasks(events or [])
        now = self._now()
        rows = [
            f"  {_since(item['at'], now) + ' ago':>12}  "
            f"{str(item['event_type']):<9}  "
            f"{_elide(item['task_title'], 40)}  · {_elide(item['request_title'], 26)}"
            for item in finished[:FINISHED_ROWS]
        ]
        if len(finished) > FINISHED_ROWS:
            rows.append(f"  … {len(finished) - FINISHED_ROWS} more")
        self._counts["finished"] = len(finished)
        return _Section("RECENTLY FINISHED", len(finished), rows)


# ---------------------------------------------------------------------------
# Event folding
# ---------------------------------------------------------------------------


def _event_time(event: Mapping[str, Any]) -> datetime | None:
    return _parse_time(event.get("created_at"))


def _running_tasks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold the event feed into the tasks that are live right now.

    The feed arrives newest-first. Walking it oldest-first and letting the
    latest lifecycle event win means a task claimed, then completed, then
    retried and claimed again is reported once, against its current claim.
    Unknown event types leave the state untouched, so tool calls and output
    events do not end a task.
    """
    states: dict[str, dict[str, Any]] = {}
    for event in reversed(events):
        event_type = str(event.get("event_type") or "")
        task_id = str(event.get("task_id") or "")
        if not task_id:
            continue
        if event_type in _START_EVENTS:
            states[task_id] = {
                "task_id": task_id,
                "task_title": event.get("task_title") or "(untitled task)",
                "request_title": event.get("request_title") or "(untitled request)",
                "claimed_at": _event_time(event),
                "running": True,
            }
        elif event_type in _END_EVENTS and task_id in states:
            states[task_id]["running"] = False

    running = [state for state in states.values() if state["running"]]
    running.sort(key=lambda item: item["claimed_at"] or datetime.min.replace(tzinfo=timezone.utc))
    return running


def _finished_tasks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The last completed/failed events, one row per task, newest first."""
    seen: set[str] = set()
    finished: list[dict[str, Any]] = []
    for event in events:
        event_type = str(event.get("event_type") or "")
        if event_type not in _FINISHED_EVENTS:
            continue
        task_id = str(event.get("task_id") or "")
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        finished.append(
            {
                "event_type": event_type,
                "task_title": event.get("task_title") or "(untitled task)",
                "request_title": event.get("request_title") or "(untitled request)",
                "at": _event_time(event),
            }
        )
    return finished


__all__ = ["ActivityPane", "REFRESH_SECONDS"]
