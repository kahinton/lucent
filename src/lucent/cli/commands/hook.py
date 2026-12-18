"""``lucent-cli hook`` — inspect and manage hook definitions.

Hooks live under ``/api/definitions/hooks``. Reads are admitted to a
``cli``-scoped key by ``CLI_ALLOWED_ROUTES`` in ``lucent/api/deps.py``; the
review decisions (approve/reject) are the only writes a CLI key may make
there. Creating, editing, and deleting a hook require a broader credential
the first-party CLI does not carry, but the routes exist and are exercised
here so the command reports the real refusal instead of hiding the action.

``get`` is the complete view: the hook's metadata, its declarative config
(including the ``tool_names`` the hook applies to), and the script body it
runs. ``create`` and ``update`` accept that body inline or from a file/stdin,
and accept the config as JSON or as repeated ``--tool`` shorthands.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "hook"

HOOKS_PATH = "/api/definitions/hooks"

#: The server caps a definitions page at 200 rows.
DEFAULT_LIMIT = 25
MAX_LIMIT = 200

STATUSES = ("proposed", "owner_approved", "active", "rejected")
TRIGGER_EVENTS = (
    "tool_call",
    "before_model_call",
    "after_model_call",
    "before_tool_call",
    "after_tool_call",
)
ACTION_TYPES = ("memory_lookup", "static_context", "command")

PREVIEW_CHARS = 160


# ---------------------------------------------------------------------------
# Argument types and parsing
# ---------------------------------------------------------------------------


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _limit(value: str) -> int:
    number = _positive_int(value)
    if number > MAX_LIMIT:
        raise argparse.ArgumentTypeError(
            f"the server caps a definitions page at {MAX_LIMIT}; got {number}"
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


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise argparse.ArgumentTypeError(
            f"expected a hook UUID, got {value!r}"
        ) from None


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``hook`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and manage hook definitions",
        description=(
            "Inspect hook definitions, and approve or reject a proposed one. "
            "A CLI key cannot create, edit, or delete a hook."
        ),
    )
    actions = parser.add_subparsers(dest="hook_command", metavar="ACTION", required=True)

    listing = actions.add_parser(
        "list",
        help="List hook definitions",
        description="List hook definitions with their status, trigger, and action.",
    )
    listing.add_argument(
        "--status",
        choices=STATUSES,
        metavar="STATUS",
        help=f"Only hooks with this status: {', '.join(STATUSES)}",
    )
    listing.add_argument(
        "--limit",
        type=_limit,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=f"Maximum hooks to show (default: {DEFAULT_LIMIT}, max: {MAX_LIMIT})",
    )
    listing.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of hooks to skip (default: 0)",
    )

    get = actions.add_parser(
        "get",
        help="Show one hook with its config, tools, and script body",
        description=(
            "Show one hook definition: metadata, declarative config (including "
            "tool_names), and the complete script body."
        ),
    )
    get.add_argument("hook_id", metavar="HOOK_ID", help="Hook UUID")

    create = actions.add_parser(
        "create",
        help="Propose a new hook definition",
        description=(
            "Create a hook definition. The server always records API-created "
            "definitions as proposed instance definitions awaiting review."
        ),
    )
    create.add_argument("--name", required=True, metavar="NAME", help="Hook name")
    create.add_argument(
        "--action-type",
        required=True,
        choices=ACTION_TYPES,
        metavar="TYPE",
        help=f"How the hook acts: {', '.join(ACTION_TYPES)}",
    )
    create.add_argument(
        "--trigger-event",
        choices=TRIGGER_EVENTS,
        default="before_tool_call",
        metavar="EVENT",
        help=f"When the hook fires (default: before_tool_call): {', '.join(TRIGGER_EVENTS)}",
    )
    create.add_argument("--description", metavar="TEXT", help="What the hook does")
    _add_body_arguments(create)
    _add_config_arguments(create)
    create.add_argument(
        "--proposal-reason",
        metavar="TEXT",
        help="Why this hook is being proposed",
    )

    update = actions.add_parser(
        "update",
        help="Edit a hook definition",
        description=(
            "Edit a hook definition. Pass at least one field. --tool merges the "
            "named tools into the hook's existing config."
        ),
    )
    update.add_argument("hook_id", metavar="HOOK_ID", help="Hook UUID")
    update.add_argument("--name", metavar="NAME", help="Hook name")
    update.add_argument("--description", metavar="TEXT", help="What the hook does")
    update.add_argument(
        "--trigger-event",
        choices=TRIGGER_EVENTS,
        metavar="EVENT",
        help=f"When the hook fires: {', '.join(TRIGGER_EVENTS)}",
    )
    update.add_argument(
        "--action-type",
        choices=ACTION_TYPES,
        metavar="TYPE",
        help=f"How the hook acts: {', '.join(ACTION_TYPES)}",
    )
    _add_body_arguments(update)
    _add_config_arguments(update)

    delete = actions.add_parser(
        "delete",
        help="Permanently delete a hook definition",
        description="Permanently delete a hook definition (confirmation required).",
    )
    delete.add_argument("hook_id", metavar="HOOK_ID", help="Hook UUID")
    delete.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the deletion (required when stdin is not a terminal)",
    )

    approve = actions.add_parser(
        "approve",
        help="Approve a proposed hook definition",
        description="Approve a proposed hook definition.",
    )
    approve.add_argument("hook_id", metavar="HOOK_ID", help="Hook UUID")

    reject = actions.add_parser(
        "reject",
        help="Reject a proposed hook definition",
        description="Reject a proposed hook definition with a required reason.",
    )
    reject.add_argument("hook_id", metavar="HOOK_ID", help="Hook UUID")
    reject.add_argument(
        "--reason",
        required=True,
        metavar="TEXT",
        help="Why the proposal is rejected (required)",
    )
    return parser


def _add_body_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--content",
        metavar="SCRIPT",
        help="The script body or static text the hook runs",
    )
    parser.add_argument(
        "--content-file",
        metavar="PATH",
        help="Read the body from PATH ('-' for stdin)",
    )


def _add_config_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        metavar="JSON",
        help="Declarative config as a JSON object (overrides the stored config)",
    )
    parser.add_argument(
        "--config-file",
        metavar="PATH",
        help="Read the config JSON from PATH ('-' for stdin)",
    )
    parser.add_argument(
        "--tool",
        action="append",
        metavar="NAME",
        help=(
            "Tool the hook applies to; repeatable. Shorthand for config "
            "tool_names. On update it merges into the existing config."
        ),
    )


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
    """Dispatch a ``hook`` action. Registered as ``COMMANDS['hook']``.

    ``stdin``, ``stdout``, and ``confirm`` are injection points for tests; the
    entrypoint passes only the parsed namespace and the resolved config.
    """
    action = getattr(args, "hook_command", None)
    out = sys.stdout if stdout is None else stdout
    in_stream = sys.stdin if stdin is None else stdin
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "create":
            return _run_create(args, config, api, in_stream, out)
        if action == "update":
            return _run_update(args, config, api, in_stream, out)
        if action == "delete":
            return _run_delete(args, config, api, in_stream, out, confirm)
        if action == "approve":
            return _run_decision(args, config, api, out, decision="approve")
        if action == "reject":
            return _run_decision(args, config, api, out, decision="reject")
        raise CliError(
            "Choose a hook action: list, get, create, update, delete, approve, or reject.",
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


def _tool_names(record: Mapping[str, Any]) -> list[str]:
    config = record.get("config")
    if not isinstance(config, Mapping):
        return []
    tools = config.get("tool_names")
    if isinstance(tools, str):
        return [tools]
    if isinstance(tools, list):
        return [str(name) for name in tools]
    return []


# -- input loading ---------------------------------------------------------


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
    if inline is not None and file_path is not None:
        raise CliError(
            f"Pass either --{what} or --{what}-file, not both.",
            exit_code=2,
            code="usage",
        )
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


def _config_argument(args: argparse.Namespace, stdin: TextIO) -> dict[str, Any] | None:
    value = _json_argument(
        getattr(args, "config", None),
        getattr(args, "config_file", None),
        stdin=stdin,
        what="config",
    )
    if value is None:
        return None
    if not isinstance(value, dict):
        raise CliError(
            "config must be a JSON object.",
            exit_code=2,
            code="invalid_config",
        )
    return dict(value)


def _text_argument(
    inline: str | None,
    file_path: str | None,
    *,
    stdin: TextIO,
    what: str,
) -> str | None:
    if inline is not None and file_path is not None:
        raise CliError(
            f"Pass either --{what} or --{what}-file, not both.",
            exit_code=2,
            code="usage",
        )
    if inline is not None:
        return inline
    if file_path is None:
        return None
    return _read_source(str(file_path), stdin, what)


def _with_tools(
    config: dict[str, Any] | None, tools: list[str] | None
) -> dict[str, Any] | None:
    if not tools:
        return config
    if config is not None and "tool_names" in config:
        raise CliError(
            "Use either --tool or a config that sets tool_names, not both.",
            exit_code=2,
            code="usage",
        )
    merged = dict(config or {})
    merged["tool_names"] = [str(name) for name in tools]
    return merged


# -- confirmation ----------------------------------------------------------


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


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if getattr(args, "status", None):
        params["status"] = args.status

    payload = _payload_dict(api.get(HOOKS_PATH, params=params), "hook list")
    items = _items(payload)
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
        out.write("No hook definitions matched.\n")
        return 0

    for index, hook in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"{_short(hook.get('id'))}  "
            f"{str(hook.get('status') or '?'):<14}  "
            f"{str(hook.get('scope') or '-'):<10}  "
            f"{hook.get('name') or '(unnamed)'}\n"
        )
        out.write(
            f"  trigger: {hook.get('trigger_event') or '?'} · "
            f"action: {hook.get('action_type') or '?'}\n"
        )
        tools = _tool_names(hook)
        if tools:
            out.write("  tools:   " + ", ".join(tools) + "\n")
        if hook.get("description"):
            out.write("  " + _preview(hook.get("description")) + "\n")
        if hook.get("proposal_reason"):
            out.write("  proposal: " + _preview(hook.get("proposal_reason")) + "\n")

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        out.write(
            "\nMore hooks exist. Next page:\n  "
            f"lucent-cli hook list --offset {next_offset}"
        )
        if getattr(args, "status", None):
            out.write(f" --status {args.status}")
        out.write("\n")
    else:
        out.write("\n")
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    hook = _payload_dict(api.get(f"{HOOKS_PATH}/{args.hook_id}"), "hook")

    if config.json_output:
        _emit(config, {"action": "get", "hook": hook})
        return 0

    _print_hook(out, hook)
    return 0


def _print_hook(out: TextIO, hook: Mapping[str, Any]) -> None:
    out.write(f"id:          {hook.get('id')}\n")
    out.write(f"name:        {hook.get('name')}\n")
    out.write(f"status:      {hook.get('status')}\n")
    out.write(f"scope:       {hook.get('scope')}\n")
    out.write(f"trigger:     {hook.get('trigger_event')}\n")
    out.write(f"action:      {hook.get('action_type')}\n")
    if hook.get("owner_user_id"):
        out.write(f"owner:       {hook.get('owner_user_id')}\n")
    if hook.get("created_by"):
        out.write(f"created by:  {hook.get('created_by')}\n")
    out.write(f"created:     {hook.get('created_at')}\n")
    out.write(f"updated:     {hook.get('updated_at')}\n")
    if hook.get("approved_at"):
        out.write(f"approved:    {hook.get('approved_at')}\n")
    if hook.get("owner_approved_at"):
        out.write(f"owner ok:    {hook.get('owner_approved_at')}\n")

    if hook.get("description"):
        out.write("\ndescription:\n")
        out.write("\n".join("  " + line for line in str(hook["description"]).splitlines()))
        out.write("\n")

    tools = _tool_names(hook)
    if tools:
        out.write("\ntools: " + ", ".join(tools) + "\n")

    config = hook.get("config")
    out.write("\nconfig:\n")
    if isinstance(config, Mapping) and config:
        rendered = json.dumps(dict(config), indent=2, sort_keys=True, ensure_ascii=False)
        out.write("\n".join("  " + line for line in rendered.splitlines()) + "\n")
    else:
        out.write("  (no config)\n")

    if hook.get("proposal_reason"):
        out.write("\nproposal reason:\n  " + str(hook["proposal_reason"]) + "\n")

    content = hook.get("content")
    out.write("\nscript body:\n")
    if content:
        out.write("\n".join("  " + line for line in str(content).splitlines()) + "\n")
    else:
        out.write("  (no script body recorded)\n")


# ---------------------------------------------------------------------------
# create / update / delete
# ---------------------------------------------------------------------------


def _run_create(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    stdin: TextIO,
    out: TextIO,
) -> int:
    body: dict[str, Any] = {
        "name": args.name,
        "action_type": args.action_type,
        "trigger_event": args.trigger_event,
        "status": "proposed",
        "scope": "instance",
        "content": _text_argument(
            getattr(args, "content", None),
            getattr(args, "content_file", None),
            stdin=stdin,
            what="content",
        )
        or "",
    }
    if args.description is not None:
        body["description"] = args.description
    hook_config = _with_tools(_config_argument(args, stdin), getattr(args, "tool", None))
    if hook_config is not None:
        body["config"] = hook_config
    if args.proposal_reason:
        body["proposal_reason"] = args.proposal_reason

    created = _payload_dict(api.post(HOOKS_PATH, json=body), "hook create")

    if config.json_output:
        _emit(config, {"action": "create", "hook": created})
        return 0

    out.write(
        f"Proposed hook {created.get('id') or '(unknown id)'}: "
        f"{created.get('name') or args.name} "
        f"({created.get('status') or 'proposed'}).\n"
    )
    out.write("Approve it with: lucent-cli hook approve <id>\n")
    return 0


def _run_update(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    stdin: TextIO,
    out: TextIO,
) -> int:
    hook_id = args.hook_id
    body: dict[str, Any] = {}
    for field in ("name", "description", "trigger_event", "action_type"):
        value = getattr(args, field, None)
        if value is not None:
            body[field] = value

    content = _text_argument(
        getattr(args, "content", None),
        getattr(args, "content_file", None),
        stdin=stdin,
        what="content",
    )
    if content is not None:
        body["content"] = content

    hook_config = _config_argument(args, stdin)
    tools = getattr(args, "tool", None)
    if tools:
        if hook_config is not None:
            raise CliError(
                "Use either --tool or --config on update, not both.",
                exit_code=2,
                code="usage",
            )
        existing = _payload_dict(api.get(f"{HOOKS_PATH}/{hook_id}"), "hook")
        existing_config = existing.get("config")
        hook_config = dict(existing_config) if isinstance(existing_config, Mapping) else {}
        hook_config["tool_names"] = [str(name) for name in tools]
    if hook_config is not None:
        body["config"] = hook_config

    if not body:
        raise CliError(
            "Nothing to update: pass at least one field.",
            exit_code=2,
            code="usage",
        )

    updated = _payload_dict(api.patch(f"{HOOKS_PATH}/{hook_id}", json=body), "hook update")

    if config.json_output:
        _emit(config, {"action": "update", "hook": updated})
        return 0

    out.write(
        f"Updated hook {updated.get('id') or hook_id}: "
        f"{updated.get('name') or '(unnamed)'} "
        f"({updated.get('status') or '?'}).\n"
    )
    return 0


def _run_delete(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    stdin: TextIO,
    out: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    hook_id = args.hook_id
    _require_confirmation(
        f"Permanently delete hook {hook_id}? This cannot be undone. [y/N] ",
        yes=bool(args.yes),
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Hook not deleted.",
    )
    api.delete(f"{HOOKS_PATH}/{hook_id}")

    if config.json_output:
        _emit(config, {"action": "delete", "deleted": True, "id": hook_id})
        return 0

    out.write(f"Deleted hook {hook_id}.\n")
    return 0


# ---------------------------------------------------------------------------
# approve / reject
# ---------------------------------------------------------------------------


def _run_decision(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    *,
    decision: str,
) -> int:
    hook_id = args.hook_id
    if decision == "reject":
        reason = str(getattr(args, "reason", "") or "").strip()
        if not reason:
            raise CliError(
                "A non-empty rejection reason is required.",
                exit_code=2,
                code="usage",
            )
        record = api.post(
            f"{HOOKS_PATH}/{hook_id}/reject", json={"reason": reason}
        )
    else:
        record = api.post(f"{HOOKS_PATH}/{hook_id}/approve")

    payload = _payload_dict(record, f"hook {decision}")

    if config.json_output:
        _emit(config, {"action": decision, "hook": payload})
        return 0

    verb = "Approved" if decision == "approve" else "Rejected"
    out.write(
        f"{verb} hook {payload.get('id') or hook_id}: "
        f"{payload.get('name') or '(unnamed)'} "
        f"({payload.get('status') or '?'}).\n"
    )
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
