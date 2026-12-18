"""``lucent-cli workflow`` — create and manage workflows from a terminal.

A workflow is a schedule row that adds a typed trigger, an ordered action
list, a request template, and review instructions. The REST surface is split:

* ``POST /api/workflows`` creates, ``GET /api/workflows`` lists, and
  ``GET /api/workflows/{id}`` reads detail with run history.
* Update, toggle, and delete live on the compatibility schedule router
  (``PUT``/``POST .../toggle``/``DELETE /api/schedules/{id}``). The
  ``/api/workflows`` router has no mutation routes for an existing row.
* The inbound ``POST /api/workflows/{id}/webhook`` route is excluded from the
  ``cli`` scope by design (server-to-server ingress); this module never calls
  it.

Authoring happens in the client where it reasonably can, so a malformed
payload is refused before it reaches the server:

* cron expressions are checked against the same 5-field grammar the server's
  ``_parse_cron`` implements;
* a webhook trigger must carry a secret meeting the server's strength bar
  (32 characters, 8 distinct);
* every action has a non-empty title and a known ``action_type``;
* a task action's ``agent_type`` is checked against the **active agent
  definitions fetched at runtime** — the same catalog the web builder and MCP
  use, never a hardcoded list.

The REST API exposes no task-kind catalog to a ``cli``-scoped key (the
registry is served only by the MCP ``list_task_kinds`` tool, which the scope
does not admit), so task kinds are left to the server's authoritative
``resolve_task_kind`` check. Nothing here hardcodes a kind list that would
drift from ``lucent.task_kinds``.

Secrets: a webhook secret is validated on input and never rendered. Every
read path strips ``webhook_secret``/``webhook_secret_hash`` and reports only
``webhook_secret_set``.

``delete`` is a hard delete that cascades run history, so it fetches the row
first to name what will be destroyed and refuses to proceed without explicit
confirmation (``--yes``, or an interactive ``y``).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient, ApiError
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "workflow"

WORKFLOWS_PATH = "/api/workflows"
SCHEDULES_PATH = "/api/schedules"
AGENTS_PATH = "/api/definitions/agents"

TRIGGER_TYPES = ("schedule", "manual", "webhook", "integration_event")
SCHEDULE_TYPES = ("once", "interval", "cron")
ACTION_TYPES = ("task", "user_interaction")

#: Mirrors ``lucent.db.schedules.MIN_WEBHOOK_SECRET_LENGTH``; a rotation must
#: clear the same bar as the initial secret.
MIN_WEBHOOK_SECRET_LENGTH = 32
MIN_WEBHOOK_SECRET_DISTINCT = 8

#: Per-field inclusive bounds of a 5-field cron expression. Sunday may be 0 or
#: 7, matching the server's ``(d - 1) % 7`` conversion.
CRON_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))

MIN_INTERVAL_SECONDS = 60
DEFAULT_LIMIT = 25
RUN_PREVIEW_CHARS = 200


# ---------------------------------------------------------------------------
# Argument types
# ---------------------------------------------------------------------------


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _interval(value: str) -> int:
    number = _positive_int(value)
    if number < MIN_INTERVAL_SECONDS:
        raise argparse.ArgumentTypeError(
            f"the server requires an interval of at least {MIN_INTERVAL_SECONDS} "
            f"seconds; got {number}"
        )
    return number


def _iso_datetime(value: str) -> str:
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an ISO 8601 date or datetime (for example "
            f"2026-01-31 or 2026-01-31T12:00:00Z), got {value!r}"
        ) from None
    return parsed.isoformat()


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise argparse.ArgumentTypeError(
            f"expected a workflow UUID, got {value!r}"
        ) from None


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _add_workflow_fields(parser: argparse.ArgumentParser, *, creating: bool) -> None:
    parser.add_argument(
        "--title",
        required=creating,
        metavar="TEXT",
        help="Workflow name" + ("" if creating else " (unchanged when omitted)"),
    )
    parser.add_argument(
        "--description",
        metavar="TEXT",
        help="Workflow description",
    )
    parser.add_argument(
        "--trigger",
        choices=TRIGGER_TYPES,
        default="schedule" if creating else None,
        metavar="KIND",
        help=(
            "Trigger kind: "
            + ", ".join(TRIGGER_TYPES)
            + (" (default: schedule)" if creating else "")
        ),
    )
    parser.add_argument(
        "--schedule-type",
        choices=SCHEDULE_TYPES,
        metavar="TYPE",
        help=(
            "How a schedule trigger fires: once, interval, or cron. Derived "
            "from --cron/--interval when omitted."
        ),
    )
    parser.add_argument(
        "--cron",
        metavar="EXPRESSION",
        help="5-field cron expression (minute hour day-of-month month day-of-week)",
    )
    parser.add_argument(
        "--interval",
        type=_interval,
        metavar="SECONDS",
        help=f"Repeat interval in seconds (minimum {MIN_INTERVAL_SECONDS})",
    )
    parser.add_argument(
        "--timezone",
        metavar="TZ",
        help="IANA timezone for a schedule trigger (default: UTC)",
    )
    parser.add_argument(
        "--max-runs",
        type=_positive_int,
        metavar="N",
        help="Stop after N scheduled runs (schedule trigger only)",
    )
    parser.add_argument(
        "--expires-at",
        type=_iso_datetime,
        metavar="DATETIME",
        help="Schedule expiration (ISO 8601, schedule trigger only)",
    )

    template = parser.add_mutually_exclusive_group()
    template.add_argument(
        "--request-template-json",
        metavar="JSON",
        help="Request template as an inline JSON object",
    )
    template.add_argument(
        "--request-template-file",
        metavar="PATH",
        help="Read the request template JSON from PATH ('-' for stdin)",
    )

    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--actions-json",
        metavar="JSON",
        help="Ordered action list as an inline JSON array",
    )
    actions.add_argument(
        "--actions-file",
        metavar="PATH",
        help="Read the ordered action list JSON from PATH ('-' for stdin)",
    )

    review = parser.add_mutually_exclusive_group()
    review.add_argument(
        "--review-instructions",
        metavar="TEXT",
        help="Reviewer checklist appended to generated request descriptions",
    )
    review.add_argument(
        "--review-instructions-file",
        metavar="PATH",
        help="Read review instructions from PATH ('-' for stdin)",
    )

    parser.add_argument(
        "--webhook-secret",
        metavar="SECRET",
        help=(
            "Shared secret for a webhook trigger. Stored only as a hash and "
            f"never echoed back. Minimum {MIN_WEBHOOK_SECRET_LENGTH} characters."
        ),
    )


def _add_toggle_flags(parser: argparse.ArgumentParser) -> None:
    state = parser.add_mutually_exclusive_group(required=True)
    state.add_argument(
        "--enable",
        dest="enable",
        action="store_true",
        help="Enable the workflow",
    )
    state.add_argument(
        "--disable",
        dest="enable",
        action="store_false",
        help="Disable the workflow so its trigger stops firing it",
    )
    parser.set_defaults(enable=None)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``workflow`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Create and manage workflows",
        description=(
            "Create and manage workflows: typed triggers, ordered actions, "
            "request templates, and review instructions."
        ),
    )
    actions = parser.add_subparsers(
        dest="workflow_command", metavar="ACTION", required=True
    )

    listing = actions.add_parser(
        "list",
        help="List workflows",
        description=(
            "List workflows. The API returns its first page (25 rows) and "
            "exposes no paging parameters on this endpoint."
        ),
    )
    listing.add_argument(
        "--status",
        metavar="STATUS",
        help="Only workflows with this status (for example active, paused, completed)",
    )
    listing.add_argument(
        "--enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Only enabled (--enabled) or disabled (--no-enabled) workflows",
    )
    listing.add_argument(
        "--trigger-type",
        choices=TRIGGER_TYPES,
        metavar="TYPE",
        help=f"Only this trigger kind: {', '.join(TRIGGER_TYPES)}",
    )

    get = actions.add_parser(
        "get",
        help="Show one workflow with its actions and run history",
        description=(
            "Show one workflow: trigger, timing, ordered actions, request "
            "template, review instructions, and recent runs."
        ),
    )
    get.add_argument("workflow_id", metavar="WORKFLOW_ID", help="Workflow UUID")

    create = actions.add_parser(
        "create",
        help="Create a workflow from the terminal",
        description=(
            "Create a workflow. Actions are an ordered JSON array supplied "
            "inline or from a file/stdin. Malformed cron expressions, weak "
            "webhook secrets, and unknown agent types are rejected before the "
            "request is sent."
        ),
    )
    _add_workflow_fields(create, creating=True)

    update = actions.add_parser(
        "update",
        help="Update a workflow (send only the fields you change)",
        description=(
            "Update a workflow. Only the flags you pass are sent. The API "
            "cannot change a workflow's schedule type once it exists."
        ),
    )
    update.add_argument("workflow_id", metavar="WORKFLOW_ID", help="Workflow UUID")
    _add_workflow_fields(update, creating=False)

    delete = actions.add_parser(
        "delete",
        help="Permanently delete a workflow and its run history (confirmation required)",
        description=(
            "Permanently delete a workflow. This is a hard delete and cascades "
            "its recorded run history. The prompt names the workflow and the "
            "runs being destroyed; it never defaults to yes."
        ),
    )
    delete.add_argument("workflow_id", metavar="WORKFLOW_ID", help="Workflow UUID")
    delete.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the deletion (required when stdin is not a terminal)",
    )

    toggle = actions.add_parser(
        "toggle",
        help="Enable or disable a workflow (confirmation required)",
        description=(
            "Enable or disable a workflow. Disabling stops its trigger from "
            "firing; enabling resumes it. Asks for confirmation unless --yes."
        ),
    )
    toggle.add_argument("workflow_id", metavar="WORKFLOW_ID", help="Workflow UUID")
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
    """Dispatch a ``workflow`` action. Registered as ``COMMANDS['workflow']``."""
    action = getattr(args, "workflow_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "create":
            return _run_create(args, config, api, out, in_stream)
        if action == "update":
            return _run_update(args, config, api, out, in_stream)
        if action == "delete":
            return _run_delete(args, config, api, out, in_stream, confirm)
        if action == "toggle":
            return _run_toggle(args, config, api, out, in_stream, confirm)
        raise CliError(
            "Choose a workflow action: list, get, create, update, delete, or toggle.",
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


def _preview(text: Any, limit: int = RUN_PREVIEW_CHARS) -> str:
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


def _sanitize_workflow(row: Any) -> dict[str, Any]:
    """Strip credential material from a workflow row and note whether it exists."""
    data = dict(row) if isinstance(row, Mapping) else {}
    secret = data.pop("webhook_secret", None)
    secret_hash = data.pop("webhook_secret_hash", None)
    data["webhook_secret_set"] = bool(secret or secret_hash)
    return data


def _enabled_label(row: Mapping[str, Any]) -> str:
    return "enabled" if row.get("enabled") else "disabled"


def _trigger_summary(row: Mapping[str, Any]) -> str:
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
# Input loading
# ---------------------------------------------------------------------------


def _read_source(path: str, stdin: TextIO, what: str) -> str:
    if path == "-":
        return stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(
            f"Cannot read {what} from {path}: {exc}",
            exit_code=2,
            code="invalid_argument",
        ) from exc


def _json_argument(
    inline: str | None,
    file_path: str | None,
    *,
    stdin: TextIO,
    what: str,
) -> Any:
    if inline is None and file_path is None:
        return None
    if inline is not None:
        text = inline
        source = "inline JSON"
    else:
        source = "stdin" if file_path == "-" else str(file_path)
        text = _read_source(str(file_path), stdin, what)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise CliError(
            f"{what} is not valid JSON ({source}): {exc}",
            exit_code=2,
            code="invalid_json",
        ) from exc


def _text_argument(
    inline: str | None,
    file_path: str | None,
    *,
    stdin: TextIO,
    what: str,
) -> str | None:
    if inline is None and file_path is None:
        return None
    if inline is not None:
        return inline
    return _read_source(str(file_path), stdin, what)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validate_actions_shape(actions: Any) -> list[dict[str, Any]]:
    if not isinstance(actions, list):
        raise CliError(
            "actions must be a JSON array of action objects.",
            exit_code=2,
            code="invalid_actions",
        )
    typed: list[dict[str, Any]] = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict):
            raise CliError(
                f"actions[{index}] must be an object, got {type(action).__name__}.",
                exit_code=2,
                code="invalid_actions",
            )
        title = action.get("title")
        if not isinstance(title, str) or not title.strip():
            raise CliError(
                f"actions[{index}] must have a non-empty 'title'.",
                exit_code=2,
                code="invalid_actions",
            )
        action_type = action.get("action_type", "task")
        if action_type not in ACTION_TYPES:
            raise CliError(
                f"actions[{index}].action_type must be one of "
                f"{', '.join(ACTION_TYPES)}; got {action_type!r}.",
                exit_code=2,
                code="invalid_actions",
            )
        typed.append(action)
    return typed


def _action_runs_as_agent(action: Mapping[str, Any]) -> bool:
    """Whether this action's ``agent_type`` is meaningful and checkable.

    Script, decision, and fusion kinds do not use ``agent_type``; rather than
    hardcode the kind catalog, this keys off the fields that select those
    kinds structurally.
    """
    if action.get("action_type", "task") != "task":
        return False
    kind = action.get("task_kind")
    if kind and str(kind) != "agent":
        return False
    if action.get("decision_config") or action.get("fusion_config"):
        return False
    return True


def _fetch_active_agent_names(api: ApiClient) -> set[str] | None:
    """Fetch the active agent-definition catalog, or ``None`` if unavailable.

    The server caps a definitions page at 200; paging is followed so a large
    catalog is still validated in full. A failure is not fatal: the server
    performs the authoritative check, and refusing a create because a
    best-effort catalog read failed would make the CLI less reliable than the
    API it wraps.
    """
    names: set[str] = set()
    offset = 0
    for _ in range(10):
        try:
            payload = api.get(
                AGENTS_PATH,
                params={"status": "active", "limit": 200, "offset": offset},
            )
        except ApiError:
            return None
        if not isinstance(payload, Mapping):
            return None
        page = payload.get("items")
        if not isinstance(page, list):
            break
        for item in page:
            if isinstance(item, Mapping) and item.get("name"):
                names.add(str(item["name"]))
        if not payload.get("has_more") or not page:
            break
        offset += len(page)
    return names


def _validate_action_agent_types(actions: list[dict[str, Any]], api: ApiClient) -> None:
    checkable = [action for action in actions if _action_runs_as_agent(action)]
    if not checkable:
        return
    names = _fetch_active_agent_names(api)
    if not names:
        # No active catalog (or it could not be read): the server validates.
        return
    unknown = sorted(
        {
            str(action.get("agent_type") or "code")
            for action in checkable
            if str(action.get("agent_type") or "code") not in names
        }
    )
    if unknown:
        preview = ", ".join(sorted(names)[:10])
        raise CliError(
            f"Unknown agent type(s): {', '.join(unknown)}. Active agent "
            f"definitions include: {preview}.",
            exit_code=2,
            code="unknown_agent_type",
        )


def _validate_cron(expression: str) -> str:
    """Check a 5-field cron expression against the server's grammar.

    Mirrors ``lucent.db.schedules._parse_cron``: ``*``, values, ranges, steps,
    and comma lists, with per-field bounds. Rejecting anything the server would
    crash on (names, ``1-5/2``) is intentional; rejecting something the server
    accepts is not, so every accepted form is exercised by the tests.
    """
    text = expression.strip()
    parts = text.split()
    if len(parts) != 5:
        raise CliError(
            f"Invalid cron expression {expression!r}: expected 5 fields "
            "(minute hour day-of-month month day-of-week).",
            exit_code=2,
            code="invalid_cron",
        )

    def fail(reason: str) -> None:
        raise CliError(
            f"Invalid cron expression {expression!r}: {reason}.",
            exit_code=2,
            code="invalid_cron",
        )

    for index, field in enumerate(parts):
        low, high = CRON_BOUNDS[index]
        if not field:
            fail("empty field")
        for item in field.split(","):
            if not item:
                fail("empty list item")
            if "/" in item:
                base, _, step_text = item.partition("/")
                try:
                    step = int(step_text)
                except ValueError:
                    fail(f"step {step_text!r} is not an integer")
                if step < 1:
                    fail("step must be at least 1")
                if base == "*":
                    continue
                # The server's parser splits on "/" first and requires an
                # integer base, so "10-20/2" is a server error, not a range.
                try:
                    value = int(base)
                except ValueError:
                    fail(f"{item!r} is not a number or step")
                if value < low or value > high:
                    fail(f"value {base!r} is outside {low}-{high}")
                continue
            if item == "*":
                continue
            if "-" in item:
                start_text, _, end_text = item.partition("-")
                try:
                    start, end = int(start_text), int(end_text)
                except ValueError:
                    fail(f"{item!r} is not a number, range, or step")
                if start > end:
                    fail(f"range {item!r} runs backwards")
            else:
                try:
                    start = end = int(item)
                except ValueError:
                    fail(f"{item!r} is not a number, range, or step")
            if start < low or end > high:
                fail(f"value {item!r} is outside {low}-{high}")
    return text


def _validate_webhook_secret(secret: str) -> str:
    value = str(secret or "").strip()
    if not value:
        raise CliError(
            "A webhook trigger requires a shared secret (--webhook-secret).",
            exit_code=2,
            code="invalid_webhook_secret",
        )
    if len(value) < MIN_WEBHOOK_SECRET_LENGTH:
        raise CliError(
            f"Webhook secret must be at least {MIN_WEBHOOK_SECRET_LENGTH} "
            f"characters (got {len(value)}). Generate one with "
            "`python -c 'import secrets; print(secrets.token_urlsafe(24))'`.",
            exit_code=2,
            code="invalid_webhook_secret",
        )
    if len(set(value)) < MIN_WEBHOOK_SECRET_DISTINCT:
        raise CliError(
            "Webhook secret has too little entropy; use a random value rather "
            "than a repeated or sequential pattern.",
            exit_code=2,
            code="invalid_webhook_secret",
        )
    return value


def _schedule_only_fields(args: argparse.Namespace) -> list[str]:
    used = []
    if getattr(args, "cron", None):
        used.append("--cron")
    if getattr(args, "interval", None) is not None:
        used.append("--interval")
    if getattr(args, "schedule_type", None):
        used.append("--schedule-type")
    if getattr(args, "timezone", None):
        used.append("--timezone")
    if getattr(args, "max_runs", None) is not None:
        used.append("--max-runs")
    if getattr(args, "expires_at", None):
        used.append("--expires-at")
    return used


# ---------------------------------------------------------------------------
# Body construction
# ---------------------------------------------------------------------------


def _build_create_body(
    args: argparse.Namespace, api: ApiClient, stdin: TextIO
) -> dict[str, Any]:
    title = (args.title or "").strip()
    if not title:
        raise CliError(
            "--title cannot be empty.", exit_code=2, code="invalid_argument"
        )
    trigger = args.trigger or "schedule"
    body: dict[str, Any] = {"title": title, "trigger_type": trigger}
    if args.description is not None:
        body["description"] = args.description

    request_template = _json_argument(
        args.request_template_json,
        args.request_template_file,
        stdin=stdin,
        what="request template",
    )
    if request_template is not None:
        if not isinstance(request_template, dict):
            raise CliError(
                "The request template must be a JSON object.",
                exit_code=2,
                code="invalid_request_template",
            )
        body["request_template"] = request_template

    actions_value = _json_argument(
        args.actions_json, args.actions_file, stdin=stdin, what="actions"
    )
    actions: list[dict[str, Any]] | None = None
    if actions_value is not None:
        actions = _validate_actions_shape(actions_value)
        body["actions"] = actions

    review = _text_argument(
        args.review_instructions,
        args.review_instructions_file,
        stdin=stdin,
        what="review instructions",
    )
    if review is not None:
        body["review_instructions"] = review

    if trigger == "schedule":
        body.update(_create_timing_fields(args))
    else:
        used = _schedule_only_fields(args)
        if used:
            raise CliError(
                f"{', '.join(used)} apply only to a schedule trigger.",
                exit_code=2,
                code="invalid_argument",
            )

    if trigger == "webhook":
        if not args.webhook_secret:
            raise CliError(
                "A webhook trigger requires --webhook-secret.",
                exit_code=2,
                code="invalid_webhook_secret",
            )
        body["webhook_secret"] = _validate_webhook_secret(args.webhook_secret)
    elif args.webhook_secret:
        raise CliError(
            "--webhook-secret applies only to a webhook trigger.",
            exit_code=2,
            code="invalid_argument",
        )

    if actions:
        _validate_action_agent_types(actions, api)
    return body


def _create_timing_fields(args: argparse.Namespace) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    schedule_type = args.schedule_type
    if schedule_type is None:
        if args.cron:
            schedule_type = "cron"
        elif args.interval is not None:
            schedule_type = "interval"
        else:
            schedule_type = "once"
    fields["schedule_type"] = schedule_type

    if schedule_type == "cron":
        if not args.cron:
            raise CliError(
                "A cron schedule requires --cron.",
                exit_code=2,
                code="invalid_cron",
            )
        if args.interval is not None:
            raise CliError(
                "--cron and --interval are mutually exclusive.",
                exit_code=2,
                code="invalid_argument",
            )
        fields["cron_expression"] = _validate_cron(args.cron)
    elif schedule_type == "interval":
        if args.interval is None:
            raise CliError(
                "An interval schedule requires --interval.",
                exit_code=2,
                code="invalid_argument",
            )
        if args.cron:
            raise CliError(
                "--cron and --interval are mutually exclusive.",
                exit_code=2,
                code="invalid_argument",
            )
        fields["interval_seconds"] = args.interval
    else:
        if args.cron or args.interval is not None:
            raise CliError(
                "A once schedule takes neither --cron nor --interval.",
                exit_code=2,
                code="invalid_argument",
            )

    if args.timezone:
        fields["timezone"] = args.timezone
    if args.max_runs is not None:
        fields["max_runs"] = args.max_runs
    if args.expires_at:
        fields["expires_at"] = args.expires_at
    return fields


def _build_update_body(
    args: argparse.Namespace,
    api: ApiClient,
    existing: Mapping[str, Any],
    stdin: TextIO,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if args.title is not None:
        title = args.title.strip()
        if not title:
            raise CliError(
                "--title cannot be empty.", exit_code=2, code="invalid_argument"
            )
        body["title"] = title
    if args.description is not None:
        body["description"] = args.description

    actions_value = _json_argument(
        args.actions_json, args.actions_file, stdin=stdin, what="actions"
    )
    actions: list[dict[str, Any]] | None = None
    if actions_value is not None:
        actions = _validate_actions_shape(actions_value)
        body["actions"] = actions

    request_template = _json_argument(
        args.request_template_json,
        args.request_template_file,
        stdin=stdin,
        what="request template",
    )
    if request_template is not None:
        if not isinstance(request_template, dict):
            raise CliError(
                "The request template must be a JSON object.",
                exit_code=2,
                code="invalid_request_template",
            )
        body["request_template"] = request_template

    review = _text_argument(
        args.review_instructions,
        args.review_instructions_file,
        stdin=stdin,
        what="review instructions",
    )
    if review is not None:
        body["review_instructions"] = review

    effective_trigger = args.trigger or existing.get("trigger_type") or "schedule"
    if args.trigger:
        body["trigger_type"] = args.trigger

    existing_trigger = existing.get("trigger_type") or "schedule"
    existing_schedule_type = str(existing.get("schedule_type") or "")
    if (
        args.trigger == "schedule"
        and existing_trigger != "schedule"
        and existing_schedule_type not in SCHEDULE_TYPES
    ):
        # ``schedule_type`` mirrors the trigger kind for non-schedule rows and
        # ScheduleUpdate cannot change it, so the switch would store an
        # inconsistent row.
        raise CliError(
            "The API cannot change a workflow's schedule type, so a "
            f"{existing_trigger!r} workflow cannot be switched to a schedule "
            "trigger; create a new workflow instead.",
            exit_code=2,
            code="unsupported_update",
        )

    if effective_trigger == "schedule":
        if args.cron is not None and args.interval is not None:
            raise CliError(
                "--cron and --interval are mutually exclusive.",
                exit_code=2,
                code="invalid_argument",
            )
        existing_type = str(existing.get("schedule_type") or "interval")
        if args.schedule_type and args.schedule_type != existing_type:
            raise CliError(
                f"The API cannot change a workflow's schedule type "
                f"(existing: {existing_type!r}, requested: {args.schedule_type!r}); "
                "create a new workflow instead.",
                exit_code=2,
                code="unsupported_update",
            )
        if args.cron is not None:
            if existing_type != "cron":
                raise CliError(
                    f"This workflow uses schedule type {existing_type!r}; --cron "
                    "cannot be applied and the API cannot change the type.",
                    exit_code=2,
                    code="unsupported_update",
                )
            body["cron_expression"] = _validate_cron(args.cron)
        if args.interval is not None:
            if existing_type != "interval":
                raise CliError(
                    f"This workflow uses schedule type {existing_type!r}; "
                    "--interval cannot be applied and the API cannot change the "
                    "type.",
                    exit_code=2,
                    code="unsupported_update",
                )
            body["interval_seconds"] = args.interval
        if args.timezone:
            raise CliError(
                "The workflow update API (PUT /api/schedules/{id}) does not "
                "accept a timezone change.",
                exit_code=2,
                code="unsupported_update",
            )
        if args.max_runs is not None:
            body["max_runs"] = args.max_runs
        if args.expires_at:
            body["expires_at"] = args.expires_at
    else:
        used = _schedule_only_fields(args)
        if used:
            raise CliError(
                f"{', '.join(used)} apply only to a schedule trigger.",
                exit_code=2,
                code="invalid_argument",
            )

    if args.webhook_secret:
        if effective_trigger != "webhook":
            raise CliError(
                "--webhook-secret applies only to a webhook trigger.",
                exit_code=2,
                code="invalid_argument",
            )
        body["webhook_secret"] = _validate_webhook_secret(args.webhook_secret)
    elif args.trigger == "webhook" and not existing.get("webhook_secret_hash"):
        raise CliError(
            "Switching a workflow to a webhook trigger requires --webhook-secret.",
            exit_code=2,
            code="invalid_webhook_secret",
        )

    if not body:
        raise CliError(
            "Nothing to update; pass at least one field.",
            exit_code=2,
            code="invalid_argument",
        )
    if actions:
        _validate_action_agent_types(actions, api)
    return body


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _fetch_workflow(api: ApiClient, workflow_id: str) -> dict[str, Any]:
    return _payload_dict(
        api.get(f"{WORKFLOWS_PATH}/{workflow_id}"), "workflow"
    )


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
    if getattr(args, "trigger_type", None):
        params["trigger_type"] = args.trigger_type

    payload = _payload_dict(api.get(WORKFLOWS_PATH, params=params), "workflow list")
    items = [_sanitize_workflow(item) for item in _items(payload)]
    total = _as_int(payload.get("total_count"), len(items))
    offset = _as_int(payload.get("offset"), 0)
    limit = _as_int(payload.get("limit"), DEFAULT_LIMIT)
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
        out.write("No workflows matched.\n")
        return 0

    for index, row in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"{_short(row.get('id'))}  "
            f"{_enabled_label(row):<8}  "
            f"{str(row.get('status') or '?'):<10}  "
            f"{_trigger_summary(row):<24}  "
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
            "\nMore workflows exist, but this server build does not expose "
            "paging on the workflow list endpoint.\n"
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
    row = _sanitize_workflow(_fetch_workflow(api, args.workflow_id))

    if config.json_output:
        _emit(config, {"action": "get", "workflow": row})
        return 0

    _print_workflow(out, row)
    return 0


def _print_workflow(out: TextIO, row: Mapping[str, Any]) -> None:
    out.write(f"id:          {row.get('id')}\n")
    out.write(f"title:       {row.get('title')}\n")
    out.write(f"trigger:     {row.get('trigger_type') or 'schedule'}\n")
    out.write(f"timing:      {_trigger_summary(row)}\n")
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
            if action.get("description"):
                out.write("      " + _preview(action["description"]) + "\n")
    else:
        out.write("\nactions:     (none; the server creates one legacy-style task)\n")

    template = row.get("request_template")
    if isinstance(template, Mapping) and template:
        out.write("\nrequest template:\n")
        out.write(
            "\n".join(
                "  " + line
                for line in json.dumps(
                    template, indent=2, ensure_ascii=False, sort_keys=True
                ).splitlines()
            )
            + "\n"
        )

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
            out.write(f"    error: {_preview(run['error'])}\n")
        elif run.get("result"):
            out.write(f"    result: {_preview(run['result'])}\n")


# ---------------------------------------------------------------------------
# create / update
# ---------------------------------------------------------------------------


def _run_create(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
) -> int:
    body = _build_create_body(args, api, stdin)
    row = _sanitize_workflow(
        _payload_dict(api.post(WORKFLOWS_PATH, json=body), "workflow create")
    )

    if config.json_output:
        _emit(
            config,
            {
                "action": "create",
                "workflow": row,
            },
        )
        return 0

    out.write(f"Created workflow {row.get('id')}.\n")
    out.write(f"Title:   {row.get('title') or body.get('title')}\n")
    out.write(f"Trigger: {row.get('trigger_type') or body.get('trigger_type')}\n")
    out.write(f"Timing:  {_trigger_summary({**row, **body})}\n")
    out.write(f"State:   {_enabled_label(row)}\n")
    if row.get("next_run_at"):
        out.write(f"Next:    {row['next_run_at']}\n")
    if body.get("webhook_secret"):
        out.write("Webhook: secret stored (hashed); it will not be shown again.\n")
    return 0


def _run_update(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
) -> int:
    existing = _fetch_workflow(api, args.workflow_id)
    body = _build_update_body(args, api, existing, stdin)
    row = _sanitize_workflow(
        _payload_dict(
            api.request("PUT", f"{SCHEDULES_PATH}/{args.workflow_id}", json=body),
            "workflow update",
        )
    )

    if config.json_output:
        _emit(
            config,
            {
                "action": "update",
                "id": args.workflow_id,
                "updated_fields": sorted(body),
                "webhook_secret_rotated": "webhook_secret" in body,
                "workflow": row,
            },
        )
        return 0

    out.write(
        f"Updated workflow {args.workflow_id}: {', '.join(sorted(body))}.\n"
    )
    out.write(f"Title:   {row.get('title')}\n")
    out.write(f"Trigger: {row.get('trigger_type')}\n")
    out.write(f"Timing:  {_trigger_summary(row)}\n")
    out.write(f"State:   {_enabled_label(row)}\n")
    if "webhook_secret" in body:
        out.write("Webhook: secret rotated (hashed); it will not be shown again.\n")
    return 0


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


def _run_delete(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    workflow_id = args.workflow_id
    row = _sanitize_workflow(_fetch_workflow(api, workflow_id))
    title = row.get("title") or "(untitled)"
    run_count = _as_int(row.get("run_count"))
    if not run_count:
        runs = row.get("runs")
        if isinstance(runs, list):
            run_count = len(runs)

    _require_confirmation(
        f'Delete workflow "{title}" ({workflow_id})? This is a permanent hard '
        f"delete: the workflow and its {run_count} recorded run(s), including "
        "run history, will be destroyed. This cannot be undone. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; the workflow was not deleted.",
    )
    try:
        api.delete(f"{SCHEDULES_PATH}/{workflow_id}")
    except ApiError as exc:
        if exc.status_code == 409:
            raise CliError(
                f"This workflow cannot be deleted: {exc}",
                code="conflict",
            ) from exc
        raise

    if config.json_output:
        _emit(
            config,
            {
                "action": "delete",
                "id": workflow_id,
                "title": title,
                "run_count": run_count,
                "deleted": True,
            },
        )
        return 0
    out.write(f'Deleted workflow "{title}" ({workflow_id}) and its run history.\n')
    return 0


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
    workflow_id = args.workflow_id
    verb = "Enable" if enabled else "Disable"
    consequence = (
        "the trigger will resume firing it"
        if enabled
        else "the trigger will stop firing it until it is enabled again"
    )
    _require_confirmation(
        f"{verb} workflow {workflow_id}? If saved, {consequence}. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled=f"Cancelled; the workflow was not {verb.lower()}d.",
    )
    row = _sanitize_workflow(
        _payload_dict(
            api.post(
                f"{SCHEDULES_PATH}/{workflow_id}/toggle", json={"enabled": enabled}
            ),
            "workflow toggle",
        )
    )
    actual = bool(row.get("enabled", enabled))

    if config.json_output:
        _emit(
            config,
            {
                "action": "toggle",
                "id": workflow_id,
                "requested_enabled": enabled,
                "enabled": actual,
                "workflow": row,
            },
        )
        return 0
    out.write(
        f"Workflow {workflow_id} is now {'enabled' if actual else 'disabled'} "
        f"(status: {row.get('status') or '?'}).\n"
    )
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
