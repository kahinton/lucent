"""``lucent-cli request`` — file, inspect, and cancel durable work.

A request is the top-level unit of durable work: a human or a script files one,
the planner/decomposer turns it into tasks, and the daemon executes them. This
group is a thin client of the request REST surface:

* ``GET /api/requests`` lists with ``status``/``source`` filters and returns the
  shared pagination envelope (``items``, ``total_count``, ``offset``,
  ``limit``, ``has_more``). Each row already carries the compact task counts
  (``task_count``, ``tasks_completed``, ``tasks_running``, ``tasks_failed``).
* ``GET /api/requests/{id}`` returns the request *with its task tree*, per-task
  event timelines, memory links, outputs, reviews, and computed ``stats``.
* ``POST /api/requests`` creates a request; tasks are then created one by one
  through ``POST /api/requests/{id}/tasks`` so a script can file authored work
  (the API has no single-shot "request + plan" REST body).
* ``PATCH /api/requests/{id}/status`` cancels.

Two behavioural contracts matter:

* **Long-running work is never implied to finish.** When a request is still in
  progress the default output says so and prints the exact command that watches
  it. ``--watch`` is explicit, prints how to interrupt it (Ctrl-C), and never
  runs in ``--json`` mode (a watch stream would produce more than one JSON
  document).
* **Cancel is gated.** It states exactly what it changes and requires
  confirmation unless ``--yes``; with no terminal it refuses rather than
  consuming piped input.

Human output contains no ANSI escapes, so a non-TTY (piped) run is clean.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "request"

REQUESTS_PATH = "/api/requests"

DEFAULT_LIMIT = 25
MAX_LIMIT = 200

#: Kept local so this module stays a pure client (no server-side imports).
REQUEST_STATUSES = (
    "pending",
    "planned",
    "in_progress",
    "review",
    "needs_rework",
    "completed",
    "failed",
    "cancelled",
    "rejection_processing",
)
REQUEST_SOURCES = ("user", "cognitive", "api", "daemon", "schedule")

#: Statuses after which no further automatic progress is expected.
_TERMINAL = frozenset({"completed", "failed", "cancelled"})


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


def _interval(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number, got {value!r}") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("interval must be greater than zero")
    return number


def _add_page_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--limit",
        type=_page_limit,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=f"Page size, 1-{MAX_LIMIT} (default: {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of requests to skip (default: 0)",
    )


def _add_watch_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Poll until the request reaches a terminal status (Ctrl-C stops)",
    )
    parser.add_argument(
        "--interval",
        type=_interval,
        default=5.0,
        metavar="SECONDS",
        help="Seconds between polls with --watch (default: 5)",
    )


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``request`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and manage requests",
        description=(
            "File, inspect, and cancel durable work requests. A request can still "
            "be in progress after a command returns; watch it explicitly with "
            "`request get <id> --watch`."
        ),
    )
    actions = parser.add_subparsers(
        dest="request_command", metavar="ACTION", required=True
    )

    list_parser = actions.add_parser(
        "list",
        help="List requests with a compact task-status summary",
        description=(
            "List requests. Each row shows the request status and a compact "
            "pending/planned/running/completed/failed task summary."
        ),
    )
    list_parser.add_argument(
        "--status",
        metavar="STATUS",
        help=f"Only these statuses (comma separated), one of: {', '.join(REQUEST_STATUSES)}",
    )
    list_parser.add_argument(
        "--source",
        metavar="SOURCE",
        help=f"Only these sources (comma separated), one of: {', '.join(REQUEST_SOURCES)}",
    )
    _add_page_args(list_parser)

    get = actions.add_parser(
        "get",
        help="Show one request with its task tree and timeline",
        description=(
            "Show one request completely: header, review budget, computed task "
            "stats, and each task with its status, agent, model, and failure "
            "reason. Use --watch to follow it until it finishes."
        ),
    )
    get.add_argument("request_id", metavar="ID", help="Request UUID")
    _add_watch_args(get)

    create = actions.add_parser(
        "create",
        help="File a request from flags or a script",
        description=(
            "File a request. --task-plan accepts a JSON array of task objects "
            "(or {\"tasks\": [...]}) inline, from @path, or from '-' for stdin; "
            "each entry is POSTed to the request's task endpoint after the "
            "request is created."
        ),
    )
    create.add_argument(
        "--title", required=True, metavar="TEXT", help="Short request title (required)"
    )
    create.add_argument(
        "--description", metavar="TEXT", help="Detailed instructions for the planner"
    )
    create.add_argument(
        "--source",
        choices=("user", "api"),
        default="user",
        metavar="SOURCE",
        help="Request source (default: user; api for scripts)",
    )
    create.add_argument(
        "--goal-id",
        metavar="MEMORY_ID",
        help="Memory id of the active goal this request advances",
    )
    create.add_argument(
        "--milestone-index",
        type=int,
        metavar="N",
        help="1-based milestone index within the goal (requires --goal-id)",
    )
    create.add_argument(
        "--task-plan",
        metavar="JSON",
        help=(
            "Task plan as a JSON array inline, @path to a file, or '-' for stdin"
        ),
    )

    cancel = actions.add_parser(
        "cancel",
        help="Cancel a request (confirmation required)",
        description=(
            "Set a request's status to cancelled. Asks for confirmation unless "
            "--yes; refuses when stdin is not a terminal rather than consuming "
            "piped input."
        ),
    )
    cancel.add_argument("request_id", metavar="ID", help="Request UUID")
    cancel.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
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
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    confirm: Callable[[str], bool] | None = None,
) -> int:
    """Dispatch a ``request`` action. Registered as ``COMMANDS['request']``."""
    action = getattr(args, "request_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            if getattr(args, "watch", False) and config.json_output:
                raise CliError(
                    "--watch cannot be combined with --json: a watch stream emits "
                    "more than one document. Drop --watch or drop --json.",
                    exit_code=2,
                    code="usage",
                )
            return _run_get(args, config, api, out)
        if action == "create":
            return _run_create(args, config, api, out, in_stream)
        if action == "cancel":
            return _run_cancel(args, config, api, out, in_stream, confirm)
        raise CliError(
            "Choose a request action: list, get, create, or cancel.",
            exit_code=2,
            code="usage",
        )
    finally:
        if owns_client:
            api.close()


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _emit(config: CliConfig, data: Any) -> None:
    emit_json(json_envelope(command=COMMAND_NAME, ok=True, data=data))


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


def _stdin_is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _prompt_stream(config: CliConfig, out: TextIO) -> TextIO:
    """Prompts must never corrupt the JSON document on stdout."""
    return sys.stderr if config.json_output else out


def _prompt_yes_no(question: str, *, stdin: TextIO, out: TextIO) -> bool:
    out.write(question)
    out.flush()
    line = stdin.readline()
    return line.strip().lower() in ("y", "yes")


def _require_confirmation(
    question: str,
    *,
    yes: bool,
    config: CliConfig,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
    cancelled: str,
) -> None:
    if yes:
        return
    if confirm is not None:
        approved = bool(confirm(question))
    elif not _stdin_is_tty(stdin):
        raise CliError(
            "Refusing to proceed without confirmation: stdin is not a terminal. "
            "Pass --yes to confirm.",
            exit_code=2,
            code="confirmation_required",
        )
    else:
        approved = _prompt_yes_no(question, stdin=stdin, out=_prompt_stream(config, out))
    if not approved:
        raise CliError(cancelled, exit_code=1, code="cancelled")


def _short(value: Any, width: int = 8) -> str:
    text = str(value or "?")
    return text[:width]


def _task_summary_from_list_row(row: Mapping[str, Any]) -> dict[str, int]:
    """Compact counts from a ``GET /api/requests`` row.

    That row carries ``task_count``, ``tasks_completed``, ``tasks_running``,
    and ``tasks_failed`` but not the pending/planned split, so the remainder is
    reported as pending/planned together.
    """
    total = _as_int(row.get("task_count"))
    completed = _as_int(row.get("tasks_completed"))
    running = _as_int(row.get("tasks_running"))
    failed = _as_int(row.get("tasks_failed"))
    pending = max(0, total - completed - running - failed)
    return {
        "total": total,
        "pending": pending,
        "planned": 0,
        "running": running,
        "completed": completed,
        "failed": failed,
    }


def _task_summary_from_active_row(row: Mapping[str, Any]) -> dict[str, int]:
    """Compact counts from a ``GET /api/requests/active`` row (exact split)."""
    return {
        "total": _as_int(row.get("tasks_total")),
        "pending": _as_int(row.get("tasks_pending")),
        "planned": _as_int(row.get("tasks_planned")),
        "running": _as_int(row.get("tasks_running")),
        "completed": _as_int(row.get("tasks_completed")),
        "failed": _as_int(row.get("tasks_failed")),
    }


def _format_task_summary(summary: Mapping[str, int]) -> str:
    pending = _as_int(summary.get("pending")) + _as_int(summary.get("planned"))
    return (
        f"{_as_int(summary.get('total'))} total · "
        f"{pending} pending/planned · "
        f"{_as_int(summary.get('running'))} running · "
        f"{_as_int(summary.get('completed'))} completed · "
        f"{_as_int(summary.get('failed'))} failed"
    )


def _is_terminal(status: Any) -> bool:
    return str(status or "") in _TERMINAL


def _watch_hint(request_id: Any) -> str:
    return (
        "Still in progress. Watch it with:\n"
        f"  lucent-cli request get {request_id} --watch"
    )


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if getattr(args, "status", None):
        params["status"] = args.status
    if getattr(args, "source", None):
        params["source"] = args.source

    payload = _payload_dict(api.get(REQUESTS_PATH, params=params), "request list")
    raw_items = payload.get("items")
    items = (
        [dict(item) for item in raw_items if isinstance(item, Mapping)]
        if isinstance(raw_items, list)
        else []
    )
    total = _as_int(payload.get("total_count"), len(items))
    offset = _as_int(payload.get("offset"), args.offset)
    limit = _as_int(payload.get("limit"), args.limit)
    has_more = bool(payload.get("has_more"))

    if config.json_output:
        _emit(
            config,
            {
                "action": "list",
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    if not items:
        out.write("No requests matched.\n")
        return 0

    any_active = False
    for index, item in enumerate(items):
        if index:
            out.write("\n")
        status = str(item.get("status") or "?")
        out.write(
            f"{_short(item.get('id'))}  {status:<14}  {item.get('title') or '(untitled)'}\n"
        )
        out.write(
            f"  tasks: {_format_task_summary(_task_summary_from_list_row(item))}\n"
        )
        out.write(
            f"  source: {item.get('source') or '?'}   "
            f"updated: {item.get('updated_at') or item.get('created_at') or '?'}\n"
        )
        if not _is_terminal(status):
            any_active = True

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        parts = ["lucent-cli", "request", "list"]
        if getattr(args, "status", None):
            parts += ["--status", str(args.status)]
        if getattr(args, "source", None):
            parts += ["--source", str(args.source)]
        parts += ["--limit", str(limit), "--offset", str(next_offset)]
        out.write("\nMore results exist. Next page:\n  " + " ".join(parts) + "\n")
    else:
        out.write("\n")
    if any_active:
        out.write(
            "\nSome work is still in progress. Watch one request with:\n"
            "  lucent-cli request get <id> --watch\n"
        )
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    request = _fetch_request(api, args.request_id)

    if config.json_output:
        _emit(config, {"action": "get", "request": request})
        return 0

    _print_request_detail(out, request)

    if getattr(args, "watch", False) and not _is_terminal(request.get("status")):
        return _watch_request(args, api, out, request)
    if not _is_terminal(request.get("status")):
        out.write("\n" + _watch_hint(request.get("id") or args.request_id) + "\n")
    return 0


def _fetch_request(api: ApiClient, request_id: Any) -> dict[str, Any]:
    return _payload_dict(api.get(f"{REQUESTS_PATH}/{request_id}"), "request")


def _print_request_detail(out: TextIO, request: Mapping[str, Any]) -> None:
    out.write(f"id:          {request.get('id')}\n")
    out.write(f"title:       {request.get('title')}\n")
    out.write(f"status:      {request.get('status')}\n")
    out.write(f"source:      {request.get('source')}\n")
    out.write(f"created:     {request.get('created_at')}\n")
    out.write(f"updated:     {request.get('updated_at')}\n")
    if request.get("completed_at"):
        out.write(f"completed:   {request.get('completed_at')}\n")
    if request.get("review_feedback"):
        out.write(f"feedback:    {request.get('review_feedback')}\n")

    review_count = request.get("review_count")
    max_reviews = request.get("max_reviews")
    if review_count is not None or max_reviews is not None:
        used = _as_int(review_count)
        cap = _as_int(max_reviews)
        remaining = max(0, cap - used)
        out.write(
            f"review:      {used}/{cap} reviews used ({remaining} remaining)\n"
        )

    stats = request.get("stats") if isinstance(request.get("stats"), Mapping) else {}
    if stats:
        out.write(f"stats:       {_format_task_summary(stats)}\n")

    description = request.get("description")
    if description:
        out.write("\ndescription:\n  " + "\n  ".join(str(description).splitlines()) + "\n")

    tasks = request.get("tasks") if isinstance(request.get("tasks"), list) else []
    out.write(f"\ntasks ({len(tasks)}):\n")
    if not tasks:
        out.write("  (none yet)\n")
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        out.write(
            f"  {_short(task.get('id'))}  {str(task.get('status') or '?'):<12}  "
            f"{task.get('title') or '(untitled)'}\n"
        )
        detail_bits = []
        if task.get("agent_type"):
            detail_bits.append(f"agent: {task.get('agent_type')}")
        if task.get("model"):
            detail_bits.append(f"model: {task.get('model')}")
        if task.get("claimed_by"):
            detail_bits.append(f"claimed by: {task.get('claimed_by')}")
        if detail_bits:
            out.write("      " + "   ".join(detail_bits) + "\n")
        if task.get("error"):
            out.write(f"      error: {task.get('error')}\n")
        if task.get("result_summary"):
            out.write(f"      result: {task.get('result_summary')}\n")

    outputs = request.get("outputs") if isinstance(request.get("outputs"), list) else []
    if outputs:
        out.write(f"\noutputs ({len(outputs)}):\n")
        for output in outputs:
            if not isinstance(output, Mapping):
                continue
            line = f"  - {output.get('title') or output.get('output_type') or 'output'}"
            if output.get("url"):
                line += f"  {output.get('url')}"
            out.write(line + "\n")


def _watch_request(
    args: argparse.Namespace,
    api: ApiClient,
    out: TextIO,
    initial: Mapping[str, Any],
) -> int:
    request_id = initial.get("id") or args.request_id
    seen = str(initial.get("status") or "")
    out.write(
        f"\nWatching request {request_id} (status: {seen})."
        " Press Ctrl-C to stop.\n"
    )
    try:
        while not _is_terminal(seen):
            time.sleep(args.interval)
            current = _fetch_request(api, request_id)
            status = str(current.get("status") or "")
            if status != seen:
                out.write(f"{time.strftime('%H:%M:%S')}  status -> {status}\n")
                out.flush()
                seen = status
        out.write(f"Request {request_id} is now {seen}.\n")
        return 0
    except KeyboardInterrupt:
        out.write("\nStopped watching.\n")
        return 130


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def _run_create(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
) -> int:
    body: dict[str, Any] = {"title": args.title, "source": args.source}
    if args.description:
        body["description"] = args.description
    if getattr(args, "goal_id", None):
        body["goal_id"] = args.goal_id
    if getattr(args, "milestone_index", None) is not None:
        if not getattr(args, "goal_id", None):
            raise CliError(
                "--milestone-index requires --goal-id.",
                exit_code=2,
                code="usage",
            )
        body["goal_milestone_index"] = args.milestone_index

    request = _payload_dict(api.post(REQUESTS_PATH, json=body), "request create")
    request_id = request.get("id")

    plan = (
        _parse_task_plan(args.task_plan, stdin)
        if getattr(args, "task_plan", None)
        else []
    )
    created_tasks: list[dict[str, Any]] = []
    for index, task in enumerate(plan):
        try:
            created = api.post(f"{REQUESTS_PATH}/{request_id}/tasks", json=task)
        except CliError as exc:
            raise CliError(
                f"Request {request_id} was created, but task {index + 1} of "
                f"{len(plan)} in the plan failed: {exc} "
                f"{len(created_tasks)} task(s) were created before the failure.",
                code="partial_task_plan",
                exit_code=1,
            ) from exc
        if isinstance(created, Mapping):
            created_tasks.append(dict(created))

    if config.json_output:
        _emit(
            config,
            {"action": "create", "request": request, "tasks": created_tasks},
        )
        return 0

    out.write(
        f"Created request {request_id} ({request.get('status') or 'pending'}).\n"
    )
    out.write(f"  title: {args.title}\n")
    if created_tasks:
        out.write(f"  tasks: {len(created_tasks)} created\n")
        for task in created_tasks:
            out.write(f"    - {_short(task.get('id'))}  {task.get('title') or ''}\n")
    elif getattr(args, "task_plan", None):
        out.write("  tasks: none created (empty plan)\n")
    out.write(
        f"\nWatch it with:\n  lucent-cli request get {request_id} --watch\n"
    )
    return 0


def _parse_task_plan(value: str, stdin: TextIO) -> list[dict[str, Any]]:
    if value == "-":
        text = stdin.read()
    elif value.startswith("@"):
        path = value[1:]
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CliError(
                f"Cannot read task plan from {path}: {exc}",
                exit_code=2,
                code="read_error",
            ) from exc
    else:
        text = value

    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise CliError(
            f"task plan is not valid JSON: {exc}",
            exit_code=2,
            code="invalid_input",
        ) from None
    if isinstance(parsed, Mapping) and isinstance(parsed.get("tasks"), list):
        parsed = parsed["tasks"]
    if not isinstance(parsed, list):
        raise CliError(
            "task plan must be a JSON array of task objects "
            '(or {"tasks": [...]}).',
            exit_code=2,
            code="invalid_input",
        )

    tasks: list[dict[str, Any]] = []
    for index, item in enumerate(parsed):
        if not isinstance(item, Mapping):
            raise CliError(
                f"task plan entry {index + 1} is not a JSON object.",
                exit_code=2,
                code="invalid_input",
            )
        if not str(item.get("title") or "").strip():
            raise CliError(
                f"task plan entry {index + 1} is missing a non-empty 'title'.",
                exit_code=2,
                code="invalid_input",
            )
        tasks.append(dict(item))
    return tasks


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------


def _run_cancel(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    request_id = args.request_id
    _require_confirmation(
        f"Cancel request {request_id}? This stops the work and cannot be undone "
        "from the CLI. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; the request was not changed.",
    )

    result = api.patch(
        f"{REQUESTS_PATH}/{request_id}/status", json={"status": "cancelled"}
    )
    request = dict(result) if isinstance(result, Mapping) else {}

    if config.json_output:
        _emit(
            config,
            {
                "action": "cancel",
                "id": request_id,
                "cancelled": True,
                "request": request,
            },
        )
        return 0

    status = request.get("status") or "cancelled"
    out.write(f"Cancelled request {request_id} (status: {status}).\n")
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
