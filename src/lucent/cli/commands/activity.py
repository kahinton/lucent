"""``lucent-cli activity`` — the active-work overview.

This is the terminal counterpart of the web dashboard's "work in progress"
panel, plus the background state the dashboard's navigation badges summarise.
It reads the core work surface and then a second, *optional* set of endpoints:

Core (required):

* ``GET /api/requests/active`` — every non-terminal request (pending, planned,
  in progress, review, needs rework, and failed work that still needs fixing)
  with exact task-status counts (``tasks_pending``, ``tasks_planned``,
  ``tasks_running``, ``tasks_completed``, ``tasks_failed``, ``tasks_total``).
* ``GET /api/requests/summary`` — aggregate request and task counts.

Background (best-effort; a failure here never fails the overview):

* ``GET /api/schedules/summary`` — the scheduler's own counts, including
  ``due_now``.
* ``GET /api/requests/queue`` and ``/queue/pending`` — the operational backlog
  and the subset ready to dispatch. Queue rows carry
  ``request_approval_status``, which is the only REST-observable signal for a
  request awaiting approval (there is no dedicated count route).
* ``GET /api/definitions/proposals`` — the pending definition reviews.
* ``GET /api/handoffs/attention-count`` — replies waiting on a human.

There is no REST read route for the daemon instance registry (the
``/api/requests/instances/*`` routes are POST-only and deliberately outside
the CLI allowlist), so daemon liveness is not shown here rather than invented.

``activity`` is its own top-level command (not a subcommand of ``request``) so
the terminal surface mirrors the goal's requests / tasks / activity split.
Human output contains no ANSI escapes, so a piped run is clean.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "activity"

ACTIVE_PATH = "/api/requests/active"
SUMMARY_PATH = "/api/requests/summary"

SCHEDULER_SUMMARY_PATH = "/api/schedules/summary"
QUEUE_PATH = "/api/requests/queue"
QUEUE_PENDING_PATH = "/api/requests/queue/pending"
PROPOSALS_PATH = "/api/definitions/proposals"
HANDOFFS_COUNT_PATH = "/api/handoffs/attention-count"

DEFAULT_LIMIT = 25
MAX_LIMIT = 200

#: How many queued rows we scan for the approval signal. The server caps this
#: endpoint at 100, so a larger backlog makes the count a lower bound.
APPROVAL_SCAN_LIMIT = 100


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _page_limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if not 1 <= number <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(
            f"page size must be between 1 and {MAX_LIMIT}, got {number}"
        )
    return number


def _offset(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError("offset cannot be negative")
    return number


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``activity`` command to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Show the active-work overview",
        description=(
            "Show requests still in flight and their task state, plus aggregate "
            "request/task counts — the terminal view of the activity dashboard."
        ),
    )
    parser.add_argument(
        "--limit",
        type=_page_limit,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=f"Maximum active requests to show, 1-{MAX_LIMIT} (default: {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of active requests to skip (default: 0)",
    )
    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(
    args: argparse.Namespace,
    config: CliConfig,
    *,
    client: ApiClient | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Run ``lucent-cli activity``. Registered as ``COMMANDS['activity']``."""
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        summary = _payload_dict(api.get(SUMMARY_PATH), "activity summary")
        active = _payload_dict(
            api.get(ACTIVE_PATH, params={"limit": args.limit, "offset": args.offset}),
            "active work",
        )
        background = _background_payload(_gather_background(api))
        return _render(args, config, out, summary, active, background)
    finally:
        if owns_client:
            api.close()


def _payload_dict(payload: Any, what: str) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise CliError(
            f"The server returned an unexpected response for {what}: expected a "
            "JSON object.",
            code="bad_response",
        )
    return dict(payload)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _short(value: Any, width: int = 8) -> str:
    return str(value or "?")[:width]


# ---------------------------------------------------------------------------
# Background state (best-effort)
# ---------------------------------------------------------------------------


def _safe_get(
    api: ApiClient, path: str, params: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """Fetch an optional endpoint, returning ``None`` if it is unavailable.

    The overview's primary data must not fail because a secondary badge source
    is missing, forbidden, or older than this client. A broad catch is
    deliberate: these endpoints are enrichment, not the command's contract.
    """
    try:
        payload = api.get(path, params=params) if params is not None else api.get(path)
    except Exception:  # noqa: BLE001 - optional enrichment, never fatal
        return None
    if not isinstance(payload, Mapping):
        return None
    return dict(payload)


def _gather_background(api: ApiClient) -> dict[str, dict[str, Any] | None]:
    return {
        "scheduler": _safe_get(api, SCHEDULER_SUMMARY_PATH),
        "queue": _safe_get(api, QUEUE_PATH, params={"limit": APPROVAL_SCAN_LIMIT}),
        "ready": _safe_get(api, QUEUE_PENDING_PATH, params={"limit": 1}),
        "proposals": _safe_get(api, PROPOSALS_PATH),
        "handoffs": _safe_get(api, HANDOFFS_COUNT_PATH),
    }


def _background_payload(
    raw: Mapping[str, dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Normalise the optional responses; ``None`` when every source failed."""
    data: dict[str, Any] = {}

    scheduler = raw.get("scheduler")
    if scheduler is not None:
        data["scheduler"] = {
            key: _as_int(scheduler.get(key))
            for key in ("total", "active", "paused", "completed", "due_now")
        }

    queue = raw.get("queue")
    if queue is not None:
        rows = queue.get("items")
        items = (
            [dict(item) for item in rows if isinstance(item, Mapping)]
            if isinstance(rows, list)
            else []
        )
        approval_requests = {
            item.get("request_id")
            for item in items
            if item.get("request_approval_status") == "pending_approval"
            and item.get("request_id")
        }
        total = _as_int(queue.get("total_count"), len(items))
        ready = raw.get("ready")
        data["backlog"] = {
            "queued_tasks": total,
            "ready_tasks": (
                _as_int(ready.get("total_count")) if ready is not None else None
            ),
            "pending_request_approvals": len(approval_requests),
            "approvals_scanned": len(items),
            "approvals_truncated": total > len(items),
        }

    proposals = raw.get("proposals")
    if proposals is not None:
        by_kind = {
            "agents": _count_rows(proposals.get("agents")),
            "skills": _count_rows(proposals.get("skills")),
            "hooks": _count_rows(proposals.get("hooks")),
            "mcp_servers": _count_rows(proposals.get("mcp_servers")),
            "tools": _count_rows(proposals.get("managed_tools")),
        }
        data["proposals"] = {
            "total": _as_int(proposals.get("total"), sum(by_kind.values())),
            "by_kind": by_kind,
        }

    handoffs = raw.get("handoffs")
    if handoffs is not None:
        data["handoffs"] = {"count": _as_int(handoffs.get("count"))}

    return data or None


def _count_rows(value: Any) -> int:
    if not isinstance(value, list):
        return 0
    return sum(1 for item in value if isinstance(item, Mapping))


def _print_background(out: TextIO, background: Mapping[str, Any]) -> None:
    out.write("\nBackground\n")

    scheduler = background.get("scheduler")
    if scheduler is not None:
        out.write(
            f"  scheduler: {scheduler['total']} workflow(s) · "
            f"{scheduler['active']} active · {scheduler['due_now']} due now\n"
        )
    else:
        out.write("  scheduler: unavailable\n")

    backlog = background.get("backlog")
    if backlog is not None:
        out.write(
            f"  backlog:   {backlog['queued_tasks']} queued task(s)"
        )
        if backlog.get("ready_tasks") is not None:
            out.write(f" · {backlog['ready_tasks']} ready to dispatch")
        out.write("\n")
        line = (
            "  approvals: "
            f"{backlog['pending_request_approvals']} request(s) awaiting approval"
        )
        if backlog.get("approvals_truncated"):
            line += (
                f" (from {backlog['approvals_scanned']} of "
                f"{backlog['queued_tasks']} queued rows)"
            )
        out.write(line + "\n")
    else:
        out.write("  backlog:   unavailable\n")

    proposals = background.get("proposals")
    if proposals is not None:
        by_kind = proposals.get("by_kind") or {}
        parts = " · ".join(
            f"{label} {_as_int(by_kind.get(key))}"
            for key, label in (
                ("agents", "agents"),
                ("skills", "skills"),
                ("hooks", "hooks"),
                ("mcp_servers", "mcp-servers"),
                ("tools", "tools"),
            )
        )
        out.write(
            f"  proposals: {proposals['total']} pending definition proposal(s) "
            f"({parts})\n"
        )
    else:
        out.write("  proposals: unavailable\n")

    handoffs = background.get("handoffs")
    if handoffs is not None:
        out.write(f"  handoffs:  {handoffs['count']} awaiting a human reply\n")
    else:
        out.write("  handoffs:  unavailable\n")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _render(
    args: argparse.Namespace,
    config: CliConfig,
    out: TextIO,
    summary: Mapping[str, Any],
    active: Mapping[str, Any],
    background: Mapping[str, Any] | None = None,
) -> int:
    raw_items = active.get("items")
    items = (
        [dict(item) for item in raw_items if isinstance(item, Mapping)]
        if isinstance(raw_items, list)
        else []
    )
    total = _as_int(active.get("total_count"), len(items))
    offset = _as_int(active.get("offset"), args.offset)
    limit = _as_int(active.get("limit"), args.limit)
    has_more = bool(active.get("has_more"))

    if config.json_output:
        data: dict[str, Any] = {
            "action": "activity",
            "summary": summary,
            "items": items,
            "total_count": total,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
        }
        # Keep the envelope stable for callers that only care about work: the
        # key appears once at least one background source answered.
        if background:
            data["background"] = dict(background)
        emit_json(json_envelope(command=COMMAND_NAME, ok=True, data=data))
        return 0

    _print_summary(out, summary)
    if background:
        _print_background(out, background)
    out.write(f"\nActive requests ({len(items)} of {total}):\n")
    if not items:
        out.write("  Nothing is in flight.\n")
        return 0

    for index, item in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"  {_short(item.get('id'))}  {str(item.get('status') or '?'):<14}  "
            f"{item.get('title') or '(untitled)'}\n"
        )
        running = _as_int(item.get("tasks_running"))
        pending = _as_int(item.get("tasks_pending")) + _as_int(item.get("tasks_planned"))
        out.write(
            f"      tasks: {_as_int(item.get('tasks_total'))} total · "
            f"{pending} pending/planned · {running} running · "
            f"{_as_int(item.get('tasks_completed'))} completed · "
            f"{_as_int(item.get('tasks_failed'))} failed\n"
        )
        out.write(
            f"      source: {item.get('source') or '?'}   "
            f"created: {item.get('created_at') or '?'}\n"
        )
        if running:
            out.write(
                f"      watch: lucent-cli request get {item.get('id')} --watch\n"
            )

    if has_more or offset + len(items) < total:
        out.write(
            "\nMore active work exists. Next page:\n  "
            f"lucent-cli activity --limit {limit} --offset {offset + len(items)}\n"
        )
    return 0


def _print_summary(out: TextIO, summary: Mapping[str, Any]) -> None:
    requests = summary.get("requests") if isinstance(summary.get("requests"), Mapping) else {}
    tasks = summary.get("tasks") if isinstance(summary.get("tasks"), Mapping) else {}
    out.write("Work overview\n")
    out.write(
        "  requests: "
        f"{_as_int(requests.get('total'))} total · "
        f"{_as_int(requests.get('active'))} active · "
        f"{_as_int(requests.get('pending'))} pending · "
        f"{_as_int(requests.get('completed'))} completed\n"
    )
    out.write(
        "  tasks:    "
        f"{_as_int(tasks.get('total'))} total · "
        f"{_as_int(tasks.get('running'))} running · "
        f"{_as_int(tasks.get('queued'))} queued · "
        f"{_as_int(tasks.get('completed'))} completed\n"
    )


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
