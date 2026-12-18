"""``lucent-cli schedule`` — inspect and toggle schedules.

A schedule and a workflow are the same row in ``schedules``; the compatibility
API under ``/api/schedules`` is the one that carries toggle, because the
``/api/workflows`` router only exposes create/list/detail/trigger. The ``cli``
key scope admits the full schedule surface, so ``list``, ``get``, and
``toggle`` all work.

``get`` returns the row with its most recent runs, which this module renders
as a readable history (time, status, request id, and the recorded error or
result). The row also carries ``webhook_secret_hash``; it is a credential
artifact and is stripped from every view and from ``--json``. A boolean
``webhook_secret_set`` tells a caller whether a secret exists without
exposing it.

``toggle`` changes whether the scheduler fires the row. It states the new
state and asks for confirmation (``--yes`` to skip); declining changes
nothing.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping
from typing import Any, TextIO
from uuid import UUID

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "schedule"

SCHEDULES_PATH = "/api/schedules"

PREVIEW_CHARS = 160
RUN_PREVIEW_CHARS = 200


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise argparse.ArgumentTypeError(
            f"expected a schedule UUID, got {value!r}"
        ) from None


def _add_toggle_flags(parser: argparse.ArgumentParser) -> None:
    state = parser.add_mutually_exclusive_group(required=True)
    state.add_argument(
        "--enable",
        dest="enable",
        action="store_true",
        help="Enable the schedule",
    )
    state.add_argument(
        "--disable",
        dest="enable",
        action="store_false",
        help="Disable the schedule so the scheduler stops firing it",
    )
    parser.set_defaults(enable=None)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``schedule`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and toggle schedules",
        description="Inspect schedules and their run history, and toggle them.",
    )
    actions = parser.add_subparsers(
        dest="schedule_command", metavar="ACTION", required=True
    )

    listing = actions.add_parser(
        "list",
        help="List schedules",
        description=(
            "List schedules. The API returns its first page (25 rows) and "
            "exposes no paging parameters on this endpoint."
        ),
    )
    listing.add_argument(
        "--status",
        metavar="STATUS",
        help="Only schedules with this status (for example active, paused, completed)",
    )
    listing.add_argument(
        "--enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Only enabled (--enabled) or disabled (--no-enabled) schedules",
    )

    get = actions.add_parser(
        "get",
        help="Show one schedule with its recent run history",
        description=(
            "Show one schedule: trigger, timing, next run, actions, and the "
            "most recent runs."
        ),
    )
    get.add_argument("schedule_id", metavar="SCHEDULE_ID", help="Schedule UUID")

    toggle = actions.add_parser(
        "toggle",
        help="Enable or disable a schedule (confirmation required)",
        description=(
            "Enable or disable a schedule. Disabling stops the scheduler from "
            "firing it; enabling resumes it. Asks for confirmation unless --yes."
        ),
    )
    toggle.add_argument("schedule_id", metavar="SCHEDULE_ID", help="Schedule UUID")
    _add_toggle_flags(toggle)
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
    """Dispatch a ``schedule`` action. Registered as ``COMMANDS['schedule']``."""
    action = getattr(args, "schedule_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "toggle":
            return _run_toggle(args, config, api, out, in_stream, confirm)
        raise CliError(
            "Choose a schedule action: list, get, or toggle.",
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
    if config.json_output:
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


def _short(value: Any, width: int = 8) -> str:
    return str(value or "?")[:width]


def _preview(text: Any, limit: int = PREVIEW_CHARS) -> str:
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return collapsed[:cut].rstrip() + "…"


def _items(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("items")
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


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
        approved = _prompt_yes_no(
            question, stdin=stdin, out=_prompt_stream(config, out)
        )
    if not approved:
        raise CliError(cancelled, exit_code=1, code="cancelled")


def _sanitize_schedule(row: Any) -> dict[str, Any]:
    """Strip credential material from a schedule row and note whether it exists."""
    data = dict(row) if isinstance(row, Mapping) else {}
    secret = data.pop("webhook_secret", None)
    secret_hash = data.pop("webhook_secret_hash", None)
    data["webhook_secret_set"] = bool(secret or secret_hash)
    return data


def _enabled_label(row: Mapping[str, Any]) -> str:
    return "enabled" if row.get("enabled") else "disabled"


def _schedule_summary(row: Mapping[str, Any]) -> str:
    trigger = str(row.get("trigger_type") or "schedule")
    schedule_type = str(row.get("schedule_type") or "")
    if trigger != "schedule":
        return trigger
    if schedule_type == "cron" and row.get("cron_expression"):
        return f"cron {row['cron_expression']}"
    if schedule_type == "interval" and row.get("interval_seconds"):
        return f"every {row['interval_seconds']}s"
    return schedule_type or "once"


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {}
    if getattr(args, "status", None):
        params["status"] = args.status
    if getattr(args, "enabled", None) is not None:
        params["enabled"] = bool(args.enabled)

    payload = _payload_dict(api.get(SCHEDULES_PATH, params=params), "schedule list")
    items = [_sanitize_schedule(item) for item in _items(payload)]

    total = _as_int(payload.get("total_count"), len(items))
    offset = _as_int(payload.get("offset"), 0)
    limit = _as_int(payload.get("limit"), 25)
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
        out.write("No schedules matched.\n")
        return 0

    for index, row in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"{_short(row.get('id'))}  "
            f"{_enabled_label(row):<8}  "
            f"{str(row.get('status') or '?'):<10}  "
            f"{_schedule_summary(row):<24}  "
            f"{row.get('title') or '(untitled)'}\n"
        )
        bits = []
        if row.get("next_run_at"):
            bits.append(f"next {row['next_run_at']}")
        if row.get("last_run_at"):
            bits.append(f"last {row['last_run_at']}")
        bits.append(f"runs {_as_int(row.get('run_count'))}")
        out.write("  " + " · ".join(bits) + "\n")

    out.write(f"\nShowing {len(items)} of {total}.")
    if has_more or offset + len(items) < total:
        out.write(
            "\nMore schedules exist, but this server build does not expose "
            "paging on the schedule list endpoint.\n"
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
    row = _sanitize_schedule(
        _payload_dict(api.get(f"{SCHEDULES_PATH}/{args.schedule_id}"), "schedule")
    )

    if config.json_output:
        _emit(config, {"action": "get", "schedule": row})
        return 0

    _print_schedule(out, row)
    return 0


def _print_schedule(out: TextIO, row: Mapping[str, Any]) -> None:
    out.write(f"id:          {row.get('id')}\n")
    out.write(f"title:       {row.get('title')}\n")
    out.write(f"trigger:     {row.get('trigger_type') or 'schedule'}\n")
    out.write(f"timing:      {_schedule_summary(row)}\n")
    if row.get("timezone"):
        out.write(f"timezone:    {row.get('timezone')}\n")
    out.write(f"state:       {_enabled_label(row)} ({row.get('status') or '?'})\n")
    out.write(f"next run:    {row.get('next_run_at') or '-'}\n")
    out.write(f"last run:    {row.get('last_run_at') or '-'}\n")
    runs_total = _as_int(row.get("run_count"))
    max_runs = row.get("max_runs")
    out.write(
        f"runs:        {runs_total}"
        + (f" of {max_runs} allowed" if max_runs is not None else "")
        + "\n"
    )
    if row.get("expires_at"):
        out.write(f"expires:     {row.get('expires_at')}\n")
    if row.get("webhook_secret_set"):
        out.write("webhook:     secret configured\n")
    out.write(f"created:     {row.get('created_at')}\n")
    out.write(f"updated:     {row.get('updated_at')}\n")
    if row.get("description"):
        out.write("\ndescription:\n")
        out.write("\n".join("  " + line for line in str(row["description"]).splitlines()))
        out.write("\n")

    actions = row.get("actions")
    if isinstance(actions, list) and actions:
        out.write(f"\nactions ({len(actions)}):\n")
        for action in actions:
            if not isinstance(action, Mapping):
                continue
            kind = action.get("task_kind") or action.get("action_type") or "task"
            out.write(
                f"  [{_as_int(action.get('sequence_order'))}] {kind}: "
                f"{action.get('title') or '(untitled)'}\n"
            )
            details = []
            if action.get("agent_type"):
                details.append(f"agent {action['agent_type']}")
            if action.get("agent_definition_id"):
                details.append(f"definition {action['agent_definition_id']}")
            if action.get("model"):
                details.append(f"model {action['model']}")
            if action.get("interaction_type"):
                details.append(f"interaction {action['interaction_type']}")
            if details:
                out.write("      " + " · ".join(details) + "\n")

    if row.get("review_instructions"):
        out.write("\nreview instructions:\n")
        out.write(
            "\n".join(
                "  " + line for line in str(row["review_instructions"]).splitlines()
            )
            + "\n"
        )

    _print_runs(out, row)


def _print_runs(out: TextIO, row: Mapping[str, Any]) -> None:
    runs = row.get("runs")
    if not isinstance(runs, list):
        runs = []
    out.write(f"\nrun history ({len(runs)}):\n")
    if not runs:
        out.write("  (no runs recorded)\n")
        return
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        out.write(
            f"  {run.get('created_at') or '?'}  "
            f"{str(run.get('status') or '?'):<10}"
        )
        if run.get("request_id"):
            out.write(f"  request {_short(run.get('request_id'))}")
        if run.get("completed_at"):
            out.write(f"  completed {run['completed_at']}")
        out.write("\n")
        if run.get("error"):
            out.write(f"    error: {_preview(run['error'], RUN_PREVIEW_CHARS)}\n")
        elif run.get("result"):
            out.write(f"    result: {_preview(run['result'], RUN_PREVIEW_CHARS)}\n")


# ---------------------------------------------------------------------------
# toggle
# ---------------------------------------------------------------------------


def _run_toggle(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    enabled = bool(args.enable)
    schedule_id = args.schedule_id
    verb = "Enable" if enabled else "Disable"
    consequence = (
        "the scheduler will resume firing it"
        if enabled
        else "the scheduler will stop firing it until it is enabled again"
    )
    _require_confirmation(
        f"{verb} schedule {schedule_id}? If saved, {consequence}. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled=f"Cancelled; the schedule was not {verb.lower()}d.",
    )
    result = _sanitize_schedule(
        _payload_dict(
            api.post(f"{SCHEDULES_PATH}/{schedule_id}/toggle", json={"enabled": enabled}),
            "schedule toggle",
        )
    )
    actual = bool(result.get("enabled", enabled))

    if config.json_output:
        _emit(
            config,
            {
                "action": "toggle",
                "id": schedule_id,
                "requested_enabled": enabled,
                "enabled": actual,
                "schedule": result,
            },
        )
        return 0
    out.write(
        f"Schedule {schedule_id} is now {'enabled' if actual else 'disabled'} "
        f"(status: {result.get('status') or '?'}).\n"
    )
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
