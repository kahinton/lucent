"""``lucent-cli task`` — inspect tasks and their debugging detail.

A task is the executable unit inside a request. The REST surface is request
scoped, and there is deliberately **no** ``GET /api/requests/tasks/{id}``
endpoint, so a task's own row is read from its parent:

* ``GET /api/requests/{id}`` returns the request with the full task tree, each
  task's batched events, memory links, outputs, and result fields.
* ``GET /api/requests/{id}/tasks`` pages a request's tasks.
* ``GET /api/requests/tasks/{task_id}/events`` and
  ``GET /api/requests/tasks/{task_id}/memories`` page one task's timeline and
  lineage directly.
* ``POST /api/requests/tasks/{task_id}/retry`` and ``/cancel`` transition it.

Because the task row is only reachable through its request, ``task get`` takes
the task id plus ``--request``. That is an honest reflection of the API, not an
arbitrary choice.

The failure view mirrors the web detail page and puts what a person debugging a
failed task needs at the top: the failure reason and the remaining request-level
rework budget (``max_reviews - review_count``), not buried under metadata.

``retry`` and ``cancel`` state exactly what they change and require confirmation
unless ``--yes``. Human output contains no ANSI escapes.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "task"

REQUESTS_PATH = "/api/requests"
TASKS_PATH = "/api/requests/tasks"

DEFAULT_EVENT_LIMIT = 200

TASK_STATUSES = (
    "pending",
    "planned",
    "claimed",
    "running",
    "completed",
    "failed",
    "cancelled",
    "needs_review",
)

#: Preview width for a memory body in the lineage view.
PREVIEW_CHARS = 200


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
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
    """Attach the ``task`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and manage tasks",
        description=(
            "Inspect tasks and their timelines. `task get` needs --request because "
            "the API exposes a task through its parent request."
        ),
    )
    actions = parser.add_subparsers(dest="task_command", metavar="ACTION", required=True)

    list_parser = actions.add_parser(
        "list",
        help="List a request's tasks",
        description="List the tasks of one request, in execution order.",
    )
    list_parser.add_argument("request_id", metavar="REQUEST_ID", help="Request UUID")
    list_parser.add_argument(
        "--status",
        metavar="STATUS",
        help=f"Only tasks with this status, one of: {', '.join(TASK_STATUSES)}",
    )
    list_parser.add_argument(
        "--limit",
        type=_positive_int,
        default=100,
        metavar="N",
        help="Maximum tasks to show (default: 100)",
    )
    list_parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of tasks to skip (default: 0)",
    )

    get = actions.add_parser(
        "get",
        help="Show a task's timeline, memories, and result",
        description=(
            "Show one task's debugging view: status, failure reason, remaining "
            "rework budget, timeline events, linked memories, and result."
        ),
    )
    get.add_argument("task_id", metavar="TASK_ID", help="Task UUID")
    get.add_argument(
        "--request",
        dest="request_id",
        required=True,
        metavar="REQUEST_ID",
        help="Parent request UUID (the API has no task-by-id GET)",
    )
    get.add_argument(
        "--events-limit",
        type=_positive_int,
        default=DEFAULT_EVENT_LIMIT,
        metavar="N",
        help=f"Maximum timeline events to fetch (default: {DEFAULT_EVENT_LIMIT})",
    )

    retry = actions.add_parser(
        "retry",
        help="Requeue a failed or needs-review task (confirmation required)",
        description=(
            "Reset a failed or needs-review task to pending so the daemon runs "
            "it again. Clears the previous result and error. Asks for "
            "confirmation unless --yes."
        ),
    )
    retry.add_argument("task_id", metavar="TASK_ID", help="Task UUID")
    retry.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )

    cancel = actions.add_parser(
        "cancel",
        help="Cancel a task (confirmation required)",
        description=(
            "Cancel a task. A pending task is cancelled immediately; a running "
            "task is interrupted by the daemon. Asks for confirmation unless "
            "--yes."
        ),
    )
    cancel.add_argument("task_id", metavar="TASK_ID", help="Task UUID")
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
    """Dispatch a ``task`` action. Registered as ``COMMANDS['task']``."""
    action = getattr(args, "task_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "retry":
            return _run_retry(args, config, api, out, in_stream, confirm)
        if action == "cancel":
            return _run_cancel(args, config, api, out, in_stream, confirm)
        raise CliError(
            "Choose a task action: list, get, retry, or cancel.",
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
    return str(value or "?")[:width]


def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return collapsed[:cut].rstrip() + "…"


def _find_task(tasks: Any, task_id: str) -> dict[str, Any] | None:
    """Depth-first search of a request's task tree for *task_id*."""
    if not isinstance(tasks, list):
        return None
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        if str(task.get("id")) == str(task_id):
            return dict(task)
        found = _find_task(task.get("sub_tasks"), task_id)
        if found is not None:
            return found
    return None


def _rework_budget(request: Mapping[str, Any]) -> dict[str, int]:
    used = _as_int(request.get("review_count"))
    cap = _as_int(request.get("max_reviews"))
    return {"reviews_used": used, "max_reviews": cap, "remaining": max(0, cap - used)}


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if getattr(args, "status", None):
        params["status"] = args.status

    payload = _payload_dict(
        api.get(f"{REQUESTS_PATH}/{args.request_id}/tasks", params=params),
        "task list",
    )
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
                "request_id": args.request_id,
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    if not items:
        out.write("No tasks matched.\n")
        return 0

    for index, task in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"{_short(task.get('id'))}  {str(task.get('status') or '?'):<12}  "
            f"{task.get('title') or '(untitled)'}\n"
        )
        bits = [f"seq {_as_int(task.get('sequence_order'))}"]
        if task.get("agent_type"):
            bits.append(f"agent {task.get('agent_type')}")
        if task.get("model"):
            bits.append(f"model {task.get('model')}")
        if task.get("claimed_by"):
            bits.append(f"claimed by {task.get('claimed_by')}")
        out.write("  " + " · ".join(bits) + "\n")
        if task.get("error"):
            out.write(f"  error: {task.get('error')}\n")

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        out.write(
            "\nMore tasks exist. Next page:\n  "
            f"lucent-cli task list {args.request_id} --offset {next_offset}\n"
        )
    else:
        out.write("\n")
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    request = _payload_dict(
        api.get(f"{REQUESTS_PATH}/{args.request_id}"), "request"
    )
    task = _find_task(request.get("tasks"), args.task_id)
    if task is None:
        raise CliError(
            f"Task {args.task_id} was not found in request {args.request_id}. "
            "Check both ids, or list them with "
            f"`lucent-cli task list {args.request_id}`.",
            code="not_found",
        )

    events = _fetch_items(
        api,
        f"{TASKS_PATH}/{args.task_id}/events",
        params={"limit": args.events_limit},
        what="task events",
    )
    memories = _fetch_items(
        api,
        f"{TASKS_PATH}/{args.task_id}/memories",
        what="task memories",
    )

    rework = _rework_budget(request)
    failed = str(task.get("status") or "") == "failed"
    failure_reason = task.get("error") if failed else None
    result = {
        "result": task.get("result"),
        "result_structured": task.get("result_structured"),
        "result_summary": task.get("result_summary"),
        "validation_status": task.get("validation_status"),
        "error": task.get("error"),
    }

    if config.json_output:
        _emit(
            config,
            {
                "action": "get",
                "request": {
                    "id": request.get("id"),
                    "title": request.get("title"),
                    "status": request.get("status"),
                },
                "task": task,
                "events": events,
                "memories": memories,
                "result": result,
                "failed": failed,
                "failure_reason": failure_reason,
                "rework": rework,
            },
        )
        return 0

    _print_task_detail(out, task, events, memories, result, failed, failure_reason, rework)
    return 0


def _fetch_items(
    api: ApiClient, path: str, *, params: Mapping[str, Any] | None = None, what: str
) -> list[dict[str, Any]]:
    payload = _payload_dict(api.get(path, params=params), what)
    raw = payload.get("items")
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _print_task_detail(
    out: TextIO,
    task: Mapping[str, Any],
    events: list[dict[str, Any]],
    memories: list[dict[str, Any]],
    result: Mapping[str, Any],
    failed: bool,
    failure_reason: Any,
    rework: Mapping[str, int],
) -> None:
    # Failure first: the reason and the remaining rework budget are what a
    # person debugging a failed task needs before anything else.
    if failed:
        out.write("!! FAILED TASK\n")
        out.write(
            "   reason: " + (str(failure_reason) if failure_reason else "(no error recorded)")
            + "\n"
        )
        out.write(
            "   rework budget: "
            f"{_as_int(rework.get('remaining'))} of "
            f"{_as_int(rework.get('max_reviews'))} reviews remaining "
            f"(used {_as_int(rework.get('reviews_used'))})\n"
        )
        out.write(f"   retry with: lucent-cli task retry {task.get('id')}\n\n")

    out.write(f"id:          {task.get('id')}\n")
    out.write(f"title:       {task.get('title')}\n")
    out.write(f"status:      {task.get('status')}\n")
    out.write(f"sequence:    {_as_int(task.get('sequence_order'))}\n")
    if task.get("agent_type"):
        out.write(f"agent:       {task.get('agent_type')}\n")
    if task.get("model"):
        out.write(f"model:       {task.get('model')}\n")
    if task.get("task_kind"):
        out.write(f"kind:        {task.get('task_kind')}\n")
    if task.get("claimed_by"):
        out.write(f"claimed by:  {task.get('claimed_by')}\n")
    out.write(f"created:     {task.get('created_at')}\n")
    out.write(f"updated:     {task.get('updated_at')}\n")
    if task.get("completed_at"):
        out.write(f"completed:   {task.get('completed_at')}\n")
    if not failed and task.get("error"):
        out.write(f"error:       {task.get('error')}\n")
    if rework.get("max_reviews"):
        out.write(
            f"rework:      {_as_int(rework.get('remaining'))} of "
            f"{_as_int(rework.get('max_reviews'))} reviews remaining\n"
        )

    description = task.get("description")
    if description:
        out.write("\ndescription:\n  " + "\n  ".join(str(description).splitlines()) + "\n")

    out.write(f"\ntimeline ({len(events)} events):\n")
    if not events:
        out.write("  (no events recorded)\n")
    for event in events:
        out.write(
            f"  {event.get('created_at') or '?'}  {event.get('event_type') or '?'}"
        )
        if event.get("detail"):
            out.write(f" — {event.get('detail')}")
        out.write("\n")

    out.write(f"\nmemories ({len(memories)}):\n")
    if not memories:
        out.write("  (no linked memories)\n")
    for memory in memories:
        relation = memory.get("relation") or "linked"
        memory_id = memory.get("memory_id") or memory.get("id")
        out.write(f"  {_short(memory_id)}  {relation}")
        if memory.get("memory_type"):
            out.write(f"  ({memory.get('memory_type')})")
        out.write("\n")
        if memory.get("content"):
            out.write("    " + _preview(memory.get("content")) + "\n")

    out.write("\nresult:\n")
    summary = result.get("result_summary")
    if summary:
        out.write(f"  summary: {summary}\n")
    structured = result.get("result_structured")
    if structured is not None:
        out.write("  structured:\n")
        out.write(
            "\n".join(
                "    " + line
                for line in json.dumps(
                    structured, indent=2, ensure_ascii=False, sort_keys=True
                ).splitlines()
            )
            + "\n"
        )
    body = result.get("result")
    if body:
        out.write("  body:\n")
        out.write("\n".join("    " + line for line in str(body).splitlines()) + "\n")
    if not summary and structured is None and not body:
        out.write("  (no result recorded)\n")
    if result.get("validation_status") and result.get("validation_status") != "not_applicable":
        out.write(f"  validation: {result.get('validation_status')}\n")


# ---------------------------------------------------------------------------
# retry / cancel
# ---------------------------------------------------------------------------


def _run_retry(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    task_id = args.task_id
    _require_confirmation(
        f"Retry task {task_id}? This resets it to pending and clears its previous "
        "result and error so the daemon runs it again. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; the task was not retried.",
    )
    result = api.post(f"{TASKS_PATH}/{task_id}/retry")
    task = dict(result) if isinstance(result, Mapping) else {}
    if config.json_output:
        _emit(
            config,
            {"action": "retry", "id": task_id, "retried": True, "task": task},
        )
        return 0
    out.write(
        f"Requeued task {task_id} (status: {task.get('status') or 'pending'}).\n"
    )
    return 0


def _run_cancel(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    task_id = args.task_id
    _require_confirmation(
        f"Cancel task {task_id}? A running task is interrupted; output already "
        "produced is kept. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; the task was not cancelled.",
    )
    result = api.post(f"{TASKS_PATH}/{task_id}/cancel")
    task = dict(result) if isinstance(result, Mapping) else {}
    cancel_requested = bool(task.get("cancel_requested"))
    if config.json_output:
        _emit(
            config,
            {
                "action": "cancel",
                "id": task_id,
                "cancelled": True,
                "cancel_requested": cancel_requested,
                "task": task,
            },
        )
        return 0
    if cancel_requested:
        out.write(
            f"Asked the daemon to stop task {task_id}; it is still running and "
            "will be cancelled once interrupted.\n"
        )
    else:
        out.write(f"Cancelled task {task_id} (status: {task.get('status') or 'cancelled'}).\n")
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
