"""``lucent-cli project`` — inspect and manage project workspaces.

A project is a user-owned workspace that groups chats, durable files, memories,
and handoffs under one name plus standing instructions. This group is a thin
client of the project REST surface:

* ``GET /api/projects`` lists the caller's projects with ``session_count`` and
  ``file_count`` and returns the shared pagination envelope (``items``,
  ``total_count``, ``offset``, ``limit``, ``has_more``).
* ``GET /api/projects/{id}`` returns one project with the same counts and its
  timestamps.
* ``POST /api/projects`` creates one; ``PATCH /api/projects/{id}`` renames it
  and/or replaces its standing instructions.
* ``GET /api/projects/{id}/files``, ``/memories``, and ``/sessions`` list the
  members filed into it.

Two boundaries this module keeps:

* **Deleting a project is not part of the CLI surface.** ``DELETE
  /api/projects/{id}`` is deliberately absent from ``CLI_ALLOWED_ROUTES``; no
  action here ever calls it. ``--help`` says so.
* **Writes are gated.** ``create`` and ``update`` state exactly what will
  change and require confirmation unless ``--yes``. With no terminal they
  refuse rather than consuming piped input — and they refuse *before* reading
  stdin even when ``--instructions -`` was requested, so a pipeline is never
  silently drained by a command that then aborts.

A 403 is classified rather than assumed: an allowlist gap is reported as a
``cli``-scope problem naming ``CLI_ALLOWED_ROUTES``, while an owner/role denial
is reported as a role problem and never mislabeled as a scope gap.

Human output contains no ANSI escapes, so a piped run is clean.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient, ApiError, ApiScopeError
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "project"

PROJECTS_PATH = "/api/projects"

DEFAULT_LIMIT = 25
MAX_LIMIT = 200

PREVIEW_CHARS = 80
NAME_COLUMN = 32

#: Role/ownership words a 403 detail uses when the denial is about *who* the
#: caller is, not *which route* a key may reach. Kept apart from the scope case
#: so the two are never conflated.
_ROLE_WORDS = ("owner", "admin", "role", "permission")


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


def _project_id(value: str) -> str:
    """Validate a project id at parse time so a typo is a usage error."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected a project UUID, got {value!r}"
        ) from None


def _add_page_args(parser: argparse.ArgumentParser, *, default: int = DEFAULT_LIMIT) -> None:
    parser.add_argument(
        "--limit",
        type=_page_limit,
        default=default,
        metavar="N",
        help=f"Page size, 1-{MAX_LIMIT} (default: {default})",
    )
    parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of rows to skip (default: 0)",
    )


def _add_id_arg(parser: argparse.ArgumentParser, action: str) -> None:
    parser.add_argument(
        "project_id",
        metavar="ID",
        type=_project_id,
        help=f"Project UUID to {action}",
    )


def _add_write_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--instructions",
        metavar="TEXT|@FILE|-",
        help="Standing instructions inline, from @path, or from '-' for stdin",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``project`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and manage project workspaces",
        description=(
            "Inspect and manage projects: named workspaces grouping chats, files, "
            "memories, and handoffs. Deleting a project is not available from the "
            "CLI — DELETE /api/projects/{id} is deliberately outside the `cli` key "
            "scope, so no action here can remove one."
        ),
    )
    actions = parser.add_subparsers(
        dest="project_command", metavar="ACTION", required=True
    )

    list_parser = actions.add_parser(
        "list",
        help="List projects with their session and file counts",
        description=(
            "List your projects, most recently updated first. Each row shows a "
            "short id, the name, and the counts of filed chats and durable files."
        ),
    )
    _add_page_args(list_parser)

    get = actions.add_parser(
        "get",
        help="Show one project in full",
        description=(
            "Show one project: name, standing instructions, member counts, and "
            "timestamps. An unknown id is reported as not found."
        ),
    )
    _add_id_arg(get, "show")

    create = actions.add_parser(
        "create",
        help="Create a project (confirmation required)",
        description=(
            "Create a project. --instructions accepts text, @path to a file, or "
            "'-' for stdin. Asks for confirmation unless --yes; refuses when stdin "
            "is not a terminal rather than consuming piped input."
        ),
    )
    create.add_argument("name", metavar="NAME", help="Project name")
    _add_write_args(create)

    update = actions.add_parser(
        "update",
        help="Rename a project and/or replace its instructions",
        description=(
            "Change a project's name and/or standing instructions. At least one "
            "of --name or --instructions is required. Asks for confirmation unless "
            "--yes; refuses when stdin is not a terminal rather than consuming "
            "piped input."
        ),
    )
    _add_id_arg(update, "update")
    update.add_argument("--name", metavar="NAME", help="New project name")
    _add_write_args(update)

    files = actions.add_parser(
        "files",
        help="List durable files filed into a project",
        description=(
            "List the durable files filed into a project, newest first. Each row "
            "shows the file id, filename, display name, MIME type, and size."
        ),
    )
    _add_id_arg(files, "inspect")
    _add_page_args(files)

    memories = actions.add_parser(
        "memories",
        help="List memories filed into a project",
        description=(
            "List the memories attached to a project, most recently updated "
            "first. Each row shows the id, type, importance, and a preview."
        ),
    )
    _add_id_arg(memories, "inspect")
    _add_page_args(memories)

    sessions = actions.add_parser(
        "sessions",
        help="List chats filed into a project",
        description=(
            "List the chat sessions filed into a project, newest activity first. "
            "Each row shows the short id, created and updated timestamps, and the "
            "message count when the server reports one."
        ),
    )
    _add_id_arg(sessions, "inspect")
    _add_page_args(sessions)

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
    """Dispatch a ``project`` action. Registered as ``COMMANDS['project']``."""
    action = getattr(args, "project_command", None)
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
            return _run_create(args, config, api, out, in_stream, confirm)
        if action == "update":
            return _run_update(args, config, api, out, in_stream, confirm)
        if action == "files":
            return _run_files(args, config, api, out)
        if action == "memories":
            return _run_memories(args, config, api, out)
        if action == "sessions":
            return _run_sessions(args, config, api, out)
        raise CliError(
            "Choose a project action: list, get, create, update, files, "
            "memories, or sessions.",
            exit_code=2,
            code="usage",
        )
    finally:
        if owns_client:
            api.close()


# ---------------------------------------------------------------------------
# HTTP helpers: one place classifies every failure
# ---------------------------------------------------------------------------


def _server_detail(exc: ApiScopeError) -> str:
    """The server's own ``detail`` string, when the body carried one."""
    payload = getattr(exc, "payload", None)
    if isinstance(payload, Mapping):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    return ""


def _classify_403(exc: ApiScopeError, method: str, route: str) -> CliError:
    """Explain a 403 without guessing which kind of denial it is.

    Two unrelated causes return 403: the ``cli`` allowlist does not admit the
    route (a deployment/scope problem, answered by ``CLI_ALLOWED_ROUTES``), or
    the signed-in user lacks the owner/admin role the endpoint requires (a role
    problem). Naming the wrong one is worse than naming neither, so classify on
    the server's detail and only default to the scope diagnosis when the body
    says nothing about a role.
    """
    detail = _server_detail(exc)
    lowered = detail.lower()
    if any(word in lowered for word in _ROLE_WORDS):
        return CliError(
            f"Permission denied ({method} {route}): this action requires a role "
            "the signed-in user does not have. This is a role problem, not an "
            f"API-key scope problem. Server said: {detail or exc}",
            exit_code=1,
            code="forbidden",
        )
    return CliError(
        f"This server's `cli` key scope does not admit {method} {route}. A CLI "
        "key is confined by CLI_ALLOWED_ROUTES in src/lucent/api/deps.py; the "
        "allowlist or the deployed server may be out of date. Note that "
        "DELETE /api/projects/{id} is deliberately excluded from the cli scope, "
        f"so project deletion is never available here. Server said: {detail or exc}",
        exit_code=1,
        code="scope_gap",
    )


def _api_call(
    api: ApiClient,
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    body: Any = None,
    not_found: str | None = None,
) -> Any:
    """One API call with 403 and 404 translated into actionable errors.

    Every project request goes through here, which is also what makes the
    "DELETE is never called" contract auditable: this helper has no DELETE arm.
    """
    try:
        if method == "GET":
            return api.get(path, params=params)
        if method == "POST":
            return api.post(path, json=body)
        if method == "PATCH":
            return api.patch(path, json=body)
        raise AssertionError(f"unsupported method {method}")
    except ApiScopeError as exc:
        raise _classify_403(exc, method, path) from exc
    except ApiError as exc:
        if exc.status_code == 404:
            raise CliError(
                not_found or f"Not found: {method} {path}.",
                exit_code=1,
                code="not_found",
            ) from exc
        raise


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


def _items(payload: Mapping[str, Any], key: str = "items") -> list[dict[str, Any]]:
    raw = payload.get(key)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _text(value: Any, default: str = "-") -> str:
    if value is None:
        return default
    text = str(value)
    return text if text.strip() else default


def _short(value: Any, width: int = 8) -> str:
    return _text(value, "?")[:width]


def _stamp(value: Any) -> str:
    """A readable timestamp for a table row (full value stays in --json)."""
    text = _text(value)
    if text == "-":
        return text
    return text.replace("T", " ")[:19]


def _preview(text: Any, limit: int = PREVIEW_CHARS) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return collapsed[:cut].rstrip() + "…"


def _human_size(value: Any) -> str:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return "-"
    if size < 1024:
        return f"{size} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PB"


def _page_values(
    payload: Mapping[str, Any], items: list[dict[str, Any]], args: argparse.Namespace
) -> tuple[int, int, int, bool]:
    total = _as_int(payload.get("total_count"), len(items))
    offset = _as_int(payload.get("offset"), getattr(args, "offset", 0))
    limit = _as_int(payload.get("limit"), getattr(args, "limit", len(items)))
    has_more = bool(payload.get("has_more"))
    return total, offset, limit, has_more


def _write_page_footer(
    out: TextIO, shown: int, total: int, offset: int, limit: int, has_more: bool
) -> None:
    out.write(f"\n{shown} of {total} shown (offset {offset}, limit {limit}).\n")
    if has_more:
        out.write(f"More available: rerun with --offset {offset + limit}.\n")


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


def _instructions_source(value: str | None) -> str:
    """Describe where instructions come from without reading them.

    Used to build the confirmation prompt, so stdin is never read before the
    gate has decided the command may proceed.
    """
    if value is None:
        return "no instructions"
    if value == "-":
        return "instructions read from stdin"
    if value.startswith("@"):
        path = value[1:]
        return f"instructions read from {path!r}"
    return f"instructions ({len(value)} characters)"


def _resolve_instructions(value: str | None, stdin: TextIO) -> str | None:
    if value is None:
        return None
    if value == "-":
        return stdin.read().rstrip("\n")
    if value.startswith("@"):
        path = value[1:]
        if not path:
            raise CliError(
                "expected a file path after '@' for --instructions.",
                exit_code=2,
                code="usage",
            )
        try:
            return Path(path).read_text(encoding="utf-8").rstrip("\n")
        except (OSError, UnicodeDecodeError) as exc:
            raise CliError(
                f"Cannot read instructions from {path}: {exc}",
                exit_code=2,
                code="read_error",
            ) from exc
    return value


def _guard_piped_stdin(
    value: str | None,
    *,
    stdin: TextIO,
    yes: bool,
    confirm: Callable[[str], bool] | None,
) -> None:
    """Refuse before reading stdin when confirmation is impossible.

    Without this, ``--instructions -`` on a pipeline would drain the pipe and
    *then* fail the confirmation gate, losing the caller's input.
    """
    if value != "-" or yes or confirm is not None:
        return
    if not _stdin_is_tty(stdin):
        raise CliError(
            "Refusing to read instructions from stdin without --yes: stdin is not "
            "a terminal, so confirmation cannot be given. Pass --yes to confirm.",
            exit_code=2,
            code="confirmation_required",
        )


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params = {"limit": args.limit, "offset": args.offset}
    payload = _payload_dict(
        _api_call(api, "GET", PROJECTS_PATH, params=params), "project list"
    )
    items = _items(payload)
    total, offset, limit, has_more = _page_values(payload, items, args)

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
        out.write("No projects found.\n")
        return 0

    out.write(
        f"{'ID':<8}  {'NAME':<{NAME_COLUMN}}  {'SESSIONS':>8}  {'FILES':>5}\n"
    )
    out.write(f"{'-' * 8}  {'-' * NAME_COLUMN}  {'-' * 8}  {'-' * 5}\n")
    for item in items:
        name = _text(item.get("name"))
        if len(name) > NAME_COLUMN:
            name = name[: NAME_COLUMN - 1] + "…"
        out.write(
            f"{_short(item.get('id')):<8}  {name:<{NAME_COLUMN}}  "
            f"{_as_int(item.get('session_count')):>8}  "
            f"{_as_int(item.get('file_count')):>5}\n"
        )
    _write_page_footer(out, len(items), total, offset, limit, has_more)
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _print_project(out: TextIO, project: Mapping[str, Any]) -> None:
    out.write(f"Name:        {_text(project.get('name'))}\n")
    out.write(f"ID:          {_text(project.get('id'), '?')}\n")
    out.write(f"Sessions:    {_as_int(project.get('session_count'))}\n")
    out.write(f"Files:       {_as_int(project.get('file_count'))}\n")
    out.write(f"Created:     {_text(project.get('created_at'))}\n")
    out.write(f"Updated:     {_text(project.get('updated_at'))}\n")
    instructions = project.get("instructions")
    out.write("Instructions:\n")
    if instructions is None or not str(instructions).strip():
        out.write("  (none)\n")
    else:
        for line in str(instructions).splitlines():
            out.write(f"  {line}\n")


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    project_id = args.project_id
    payload = _api_call(
        api,
        "GET",
        f"{PROJECTS_PATH}/{project_id}",
        not_found=(
            f"No project found with id {project_id}. Check it with "
            "`lucent-cli project list`."
        ),
    )
    project = _payload_dict(payload, "project get")

    if config.json_output:
        _emit(config, {"action": "get", "project": project})
        return 0

    _print_project(out, project)
    return 0


# ---------------------------------------------------------------------------
# create / update
# ---------------------------------------------------------------------------


def _run_create(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    name = str(args.name).strip()
    if not name:
        raise CliError("Project name cannot be empty.", exit_code=2, code="usage")

    _guard_piped_stdin(
        args.instructions, stdin=stdin, yes=args.yes, confirm=confirm
    )
    _require_confirmation(
        f"Create project {name!r} with {_instructions_source(args.instructions)}? [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Project creation cancelled; nothing was created.",
    )

    instructions = _resolve_instructions(args.instructions, stdin)
    body: dict[str, Any] = {"name": name}
    if instructions is not None:
        body["instructions"] = instructions

    project = _payload_dict(
        _api_call(api, "POST", PROJECTS_PATH, body=body), "project create"
    )

    if config.json_output:
        _emit(config, {"action": "create", "project": project})
        return 0

    out.write(f"Created project {_text(project.get('id'), '?')}.\n")
    out.write(f"  name: {_text(project.get('name'), name)}\n")
    out.write(
        f"  instructions: {'set' if instructions is not None else 'none'}\n"
    )
    return 0


def _run_update(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    name = args.name
    if name is not None:
        name = str(name).strip()
        if not name:
            raise CliError("Project name cannot be empty.", exit_code=2, code="usage")
    if name is None and args.instructions is None:
        raise CliError(
            "Nothing to update: pass --name and/or --instructions.",
            exit_code=2,
            code="usage",
        )

    changes: list[str] = []
    if name is not None:
        changes.append(f"set name to {name!r}")
    if args.instructions is not None:
        changes.append(f"replace {_instructions_source(args.instructions)}")

    _guard_piped_stdin(
        args.instructions, stdin=stdin, yes=args.yes, confirm=confirm
    )
    _require_confirmation(
        f"Update project {args.project_id}: {'; '.join(changes)}? [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Project update cancelled; nothing was changed.",
    )

    instructions = _resolve_instructions(args.instructions, stdin)
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if instructions is not None:
        body["instructions"] = instructions

    project = _payload_dict(
        _api_call(
            api,
            "PATCH",
            f"{PROJECTS_PATH}/{args.project_id}",
            body=body,
            not_found=(
                f"Cannot update project {args.project_id}: it does not exist or "
                "is not yours."
            ),
        ),
        "project update",
    )

    if config.json_output:
        _emit(config, {"action": "update", "project": project})
        return 0

    out.write(f"Updated project {args.project_id}.\n")
    for change in changes:
        out.write(f"  {change}\n")
    return 0


# ---------------------------------------------------------------------------
# files / memories / sessions
# ---------------------------------------------------------------------------


def _run_files(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    path = f"{PROJECTS_PATH}/{args.project_id}/files"
    payload = _payload_dict(
        _api_call(
            api,
            "GET",
            path,
            params={"limit": args.limit, "offset": args.offset},
            not_found=(
                f"No project found with id {args.project_id}. Check it with "
                "`lucent-cli project list`."
            ),
        ),
        "project files",
    )
    items = _items(payload)
    total, offset, limit, has_more = _page_values(payload, items, args)

    if config.json_output:
        _emit(
            config,
            {
                "action": "files",
                "project_id": args.project_id,
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    if not items:
        out.write("No files filed into this project.\n")
        return 0

    out.write(
        f"{'ID':<8}  {'FILENAME':<24}  {'DISPLAY NAME':<24}  "
        f"{'MIME TYPE':<24}  {'SIZE':>9}\n"
    )
    out.write(
        f"{'-' * 8}  {'-' * 24}  {'-' * 24}  {'-' * 24}  {'-' * 9}\n"
    )
    for item in items:
        out.write(
            f"{_short(item.get('id')):<8}  "
            f"{_text(item.get('filename'))[:24]:<24}  "
            f"{_text(item.get('display_name'))[:24]:<24}  "
            f"{_text(item.get('mime_type'))[:24]:<24}  "
            f"{_human_size(item.get('size_bytes')):>9}\n"
        )
    _write_page_footer(out, len(items), total, offset, limit, has_more)
    return 0


def _run_memories(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    path = f"{PROJECTS_PATH}/{args.project_id}/memories"
    payload = _payload_dict(
        _api_call(
            api,
            "GET",
            path,
            params={"limit": args.limit, "offset": args.offset},
            not_found=(
                f"No project found with id {args.project_id}. Check it with "
                "`lucent-cli project list`."
            ),
        ),
        "project memories",
    )
    items = _items(payload)
    total, offset, limit, has_more = _page_values(payload, items, args)

    if config.json_output:
        _emit(
            config,
            {
                "action": "memories",
                "project_id": args.project_id,
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    if not items:
        out.write("No memories filed into this project.\n")
        return 0

    out.write(f"{'ID':<8}  {'TYPE':<12}  {'IMPORTANCE':>10}  PREVIEW\n")
    out.write(f"{'-' * 8}  {'-' * 12}  {'-' * 10}  {'-' * 40}\n")
    for item in items:
        out.write(
            f"{_short(item.get('id')):<8}  "
            f"{_text(item.get('type'))[:12]:<12}  "
            f"{_as_int(item.get('importance')):>10}  "
            f"{_preview(item.get('content'))}\n"
        )
    _write_page_footer(out, len(items), total, offset, limit, has_more)
    return 0


def _run_sessions(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    path = f"{PROJECTS_PATH}/{args.project_id}/sessions"
    payload = _payload_dict(
        _api_call(
            api,
            "GET",
            path,
            params={"limit": args.limit, "offset": args.offset},
            not_found=(
                f"No project found with id {args.project_id}. Check it with "
                "`lucent-cli project list`."
            ),
        ),
        "project sessions",
    )
    items = _items(payload)
    total, offset, limit, has_more = _page_values(payload, items, args)

    if config.json_output:
        _emit(
            config,
            {
                "action": "sessions",
                "project_id": args.project_id,
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    if not items:
        out.write("No sessions filed into this project.\n")
        return 0

    out.write(f"{'ID':<8}  {'CREATED':<19}  {'UPDATED':<19}  {'MESSAGES':>8}\n")
    out.write(f"{'-' * 8}  {'-' * 19}  {'-' * 19}  {'-' * 8}\n")
    for item in items:
        messages = item.get("message_count")
        shown = "-" if messages is None else str(_as_int(messages))
        out.write(
            f"{_short(item.get('id')):<8}  "
            f"{_stamp(item.get('created_at')):<19}  "
            f"{_stamp(item.get('updated_at')):<19}  "
            f"{shown:>8}\n"
        )
    _write_page_footer(out, len(items), total, offset, limit, has_more)
    return 0
