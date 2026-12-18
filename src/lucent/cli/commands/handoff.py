"""``lucent-cli handoff`` — pending human-in-the-loop threads.

A handoff is how Lucent (or a daemon/workflow) asks a person for something and
keeps the thread with its lineage. The REST surface:

* ``GET /api/handoffs`` lists the caller's handoffs with the shared pagination
  envelope, filtered to the open statuses unless ``--include-resolved`` is
  given (the server's default) and carrying a last-message preview per row.
* ``GET /api/handoffs/{id}`` returns one handoff *with its messages and
  references*.
* ``POST /api/handoffs/{id}/resolve`` closes it as processed, with an optional
  note.

``resolve`` states what it changes and requires confirmation unless ``--yes``;
it refuses on a non-terminal stdin rather than consuming piped input. Human
output contains no ANSI escapes.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "handoff"

HANDOFFS_PATH = "/api/handoffs"

DEFAULT_LIMIT = 25
MAX_LIMIT = 100

INTERACTION_TYPES = (
    "message",
    "clarification",
    "review",
    "decision",
    "workflow_output",
    "handoff",
)

PREVIEW_CHARS = 160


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
    """Attach the ``handoff`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and resolve pending handoffs",
        description=(
            "Inspect the human-in-the-loop threads Lucent is waiting on and "
            "resolve them. Resolved and dismissed handoffs are hidden from "
            "`list` unless --include-resolved is passed."
        ),
    )
    actions = parser.add_subparsers(
        dest="handoff_command", metavar="ACTION", required=True
    )

    list_parser = actions.add_parser(
        "list",
        help="List pending handoffs",
        description="List the caller's active handoffs with a last-message preview.",
    )
    list_parser.add_argument(
        "--status",
        metavar="STATUS",
        help="Only handoffs with this status (open, waiting_on_user, responded, "
        "resolved, dismissed)",
    )
    list_parser.add_argument(
        "--include-resolved",
        action="store_true",
        help="Include resolved and dismissed handoffs",
    )
    list_parser.add_argument(
        "--limit",
        type=_page_limit,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=f"Page size, 1-{MAX_LIMIT} (default: {DEFAULT_LIMIT})",
    )
    list_parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of handoffs to skip (default: 0)",
    )

    get = actions.add_parser(
        "get",
        help="Show one handoff, its thread, and its references",
        description="Show one handoff completely, including every message and reference.",
    )
    get.add_argument("handoff_id", metavar="ID", help="Handoff UUID")

    resolve = actions.add_parser(
        "resolve",
        help="Resolve a handoff (confirmation required)",
        description=(
            "Mark a handoff resolved after its response has been processed. "
            "Asks for confirmation unless --yes."
        ),
    )
    resolve.add_argument("handoff_id", metavar="ID", help="Handoff UUID")
    resolve.add_argument(
        "--note",
        metavar="TEXT",
        help="Optional note recorded with the resolution",
    )
    resolve.add_argument(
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
    """Dispatch a ``handoff`` action. Registered as ``COMMANDS['handoff']``."""
    action = getattr(args, "handoff_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "resolve":
            return _run_resolve(args, config, api, out, in_stream, confirm)
        raise CliError(
            "Choose a handoff action: list, get, or resolve.",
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


def _preview(text: Any, limit: int = PREVIEW_CHARS) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return collapsed[:cut].rstrip() + "…"


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if getattr(args, "status", None):
        params["status"] = args.status
    if getattr(args, "include_resolved", False):
        params["include_resolved"] = "true"

    payload = _payload_dict(api.get(HANDOFFS_PATH, params=params), "handoff list")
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
        out.write("No handoffs matched.\n")
        return 0

    for index, item in enumerate(items):
        if index:
            out.write("\n")
        marker = "  [needs response]" if item.get("needs_response") else ""
        out.write(
            f"{_short(item.get('id'))}  {str(item.get('status') or '?'):<14}  "
            f"{item.get('interaction_type') or 'message'}{marker}\n"
        )
        out.write(f"  {item.get('title') or '(untitled)'}\n")
        out.write(
            f"  source: {item.get('source') or '?'} · "
            f"messages: {_as_int(item.get('message_count'))} · "
            f"references: {_as_int(item.get('reference_count'))}\n"
        )
        if item.get("last_message_body"):
            sender = item.get("last_message_sender") or "?"
            out.write(f"  last ({sender}): {_preview(item.get('last_message_body'))}\n")

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        parts = ["lucent-cli", "handoff", "list"]
        if getattr(args, "status", None):
            parts += ["--status", str(args.status)]
        if getattr(args, "include_resolved", False):
            parts.append("--include-resolved")
        parts += ["--limit", str(limit), "--offset", str(next_offset)]
        out.write("\nMore handoffs exist. Next page:\n  " + " ".join(parts) + "\n")
    else:
        out.write("\n")
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    handoff = _payload_dict(
        api.get(f"{HANDOFFS_PATH}/{args.handoff_id}"), "handoff"
    )
    if config.json_output:
        _emit(config, {"action": "get", "handoff": handoff})
        return 0
    _print_handoff(out, handoff)
    return 0


def _print_handoff(out: TextIO, handoff: Mapping[str, Any]) -> None:
    out.write(f"id:          {handoff.get('id')}\n")
    out.write(f"title:       {handoff.get('title')}\n")
    out.write(f"status:      {handoff.get('status')}\n")
    out.write(f"type:        {handoff.get('interaction_type')}\n")
    out.write(f"source:      {handoff.get('source')}\n")
    out.write(f"created:     {handoff.get('created_at')}\n")
    out.write(f"updated:     {handoff.get('updated_at')}\n")
    if handoff.get("requires_response"):
        out.write("requires:    a response\n")
    if handoff.get("response_prompt"):
        out.write(f"prompt:      {handoff.get('response_prompt')}\n")
    if handoff.get("resolved_at"):
        out.write(f"resolved:    {handoff.get('resolved_at')}\n")

    body = handoff.get("body")
    if body:
        out.write("\nbody:\n  " + "\n  ".join(str(body).splitlines()) + "\n")

    references = handoff.get("references") if isinstance(handoff.get("references"), list) else []
    out.write(f"\nreferences ({len(references)}):\n")
    if not references:
        out.write("  (none)\n")
    for ref in references:
        if not isinstance(ref, Mapping):
            continue
        label = ref.get("label") or ref.get("reference_type") or "reference"
        line = f"  - {label}"
        if ref.get("reference_id"):
            line += f"  {ref.get('reference_id')}"
        if ref.get("url"):
            line += f"  {ref.get('url')}"
        out.write(line + "\n")

    messages = handoff.get("messages") if isinstance(handoff.get("messages"), list) else []
    out.write(f"\nthread ({len(messages)} messages):\n")
    if not messages:
        out.write("  (no messages)\n")
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        out.write(
            f"  [{message.get('created_at') or '?'}] "
            f"{message.get('sender_type') or '?'}: "
            f"{_preview(message.get('body'), limit=400)}\n"
        )


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------


def _run_resolve(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    handoff_id = args.handoff_id
    note_suffix = f" with note {args.note!r}" if args.note else ""
    _require_confirmation(
        f"Resolve handoff {handoff_id}{note_suffix}? This marks it processed and "
        "removes it from the pending list. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; the handoff was not resolved.",
    )
    body: dict[str, Any] = {}
    if args.note:
        body["note"] = args.note
    result = api.post(f"{HANDOFFS_PATH}/{handoff_id}/resolve", json=body)
    handoff = dict(result) if isinstance(result, Mapping) else {}

    if config.json_output:
        _emit(
            config,
            {
                "action": "resolve",
                "id": handoff_id,
                "resolved": True,
                "handoff": handoff,
            },
        )
        return 0
    out.write(f"Resolved handoff {handoff_id}.\n")
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
