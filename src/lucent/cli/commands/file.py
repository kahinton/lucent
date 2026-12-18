"""``lucent-cli file`` — browse, read, edit, export, and file user files.

User files are durable, owner-scoped artifacts. The REST surface:

* ``GET /api/files`` lists (paged, ``include_archived`` optional) and
  ``GET /api/files/{id}`` returns provider-independent metadata.
* ``GET /api/files/{id}/content`` returns the **raw bytes** with a media type;
  it is not a JSON endpoint. The content is fetched through the shared
  :class:`~lucent.cli.client.ApiClient`'s configured transport and credential so
  the CLI never grows a second HTTP stack, but the raw body is read directly
  rather than through the JSON decoder that every other call uses.
* ``PATCH /api/files/{id}`` replaces content and creates a revision.
* ``GET /api/projects/{project_id}/files`` lists project-filed files and
  ``POST /api/projects/{project_id}/files`` files existing files into a project.

Two safety contracts:

* **`read` refuses binary.** A file whose media type is binary, or whose bytes
  contain a NUL or do not decode as UTF-8, is never written to the terminal. The
  error names the file and points at ``file export``, which writes bytes to a
  path instead of the terminal.
* **`edit` and `project` are gated.** Each states what it changes and requires
  confirmation unless ``--yes``; with no terminal it refuses rather than
  consuming piped input.

The project routes are not yet in the server-side CLI allowlist (a sibling
change adds them); until that lands a CLI key receives HTTP 403 and the error
the client reports names the missing scope. Human output has no ANSI escapes.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "file"

FILES_PATH = "/api/files"
PROJECTS_PATH = "/api/projects"

DEFAULT_LIMIT = 25
MAX_LIMIT = 100

_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_MIME_TYPES = frozenset(
    {
        "application/json",
        "application/ld+json",
        "application/xml",
        "application/xhtml+xml",
        "application/javascript",
        "application/x-javascript",
        "application/x-yaml",
        "application/yaml",
        "application/x-sh",
        "application/x-shellscript",
        "application/x-python",
        "application/x-httpd-php",
        "application/graphql",
        "application/csv",
        "application/sql",
        "application/x-tex",
    }
)
_BINARY_MIME_PREFIXES = ("image/", "audio/", "video/", "font/")
_BINARY_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/octet-stream",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/wasm",
    }
)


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
    """Attach the ``file`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Browse, read, edit, export, and project user files",
        description=(
            "Browse and work with your durable user files. `read` refuses binary "
            "content; use `export` to save bytes to a path."
        ),
    )
    actions = parser.add_subparsers(dest="file_command", metavar="ACTION", required=True)

    list_parser = actions.add_parser(
        "list",
        help="List your files (optionally within a project)",
        description="List files owned by you, or the files filed into a project.",
    )
    list_parser.add_argument(
        "--project",
        metavar="PROJECT_ID",
        help="List files filed into this project instead of all your files",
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
        help="Number of files to skip (default: 0)",
    )
    list_parser.add_argument(
        "--include-archived",
        action="store_true",
        help="Include archived files (ignored, and rejected, with --project)",
    )

    get = actions.add_parser(
        "get",
        help="Show one file's metadata",
        description="Show one file's metadata (not its content).",
    )
    get.add_argument("file_id", metavar="ID", help="File id or filename")

    read = actions.add_parser(
        "read",
        help="Print a text file's content to stdout",
        description=(
            "Print a text file's content to stdout. Binary content is refused; "
            "use `export` to save it to a path."
        ),
    )
    read.add_argument("file_id", metavar="ID", help="File id or filename")

    edit = actions.add_parser(
        "edit",
        help="Replace a text file's content (confirmation required)",
        description=(
            "Replace a file's content with --content, --content-file, or stdin "
            "and create a new immutable revision. Asks for confirmation unless "
            "--yes."
        ),
    )
    edit.add_argument("file_id", metavar="ID", help="File id or filename")
    source = edit.add_mutually_exclusive_group()
    source.add_argument("--content", metavar="TEXT", help="New content")
    source.add_argument(
        "--content-file",
        metavar="PATH",
        help='Read new content from PATH; "-" reads stdin',
    )
    edit.add_argument(
        "--summary",
        metavar="TEXT",
        help="Change summary recorded with the new revision",
    )
    edit.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )

    export = actions.add_parser(
        "export",
        help="Save a file's raw bytes to a path",
        description=(
            "Download a file's bytes to a path (default: its filename in the "
            "current directory). Use '-' with --output to write raw bytes to "
            "stdout."
        ),
    )
    export.add_argument("file_id", metavar="ID", help="File id or filename")
    export.add_argument(
        "--output",
        metavar="PATH",
        help="Where to write the bytes (default: the file's filename; '-' for stdout)",
    )
    export.add_argument(
        "--yes",
        action="store_true",
        help="Overwrite an existing output file without prompting",
    )

    project = actions.add_parser(
        "project",
        help="File existing files into a project (confirmation required)",
        description=(
            "Move files you own into a project. Asks for confirmation unless "
            "--yes. Note: the project routes must be in the server's CLI "
            "allowlist for a CLI key to use them."
        ),
    )
    project.add_argument(
        "--file-id",
        dest="file_ids",
        action="append",
        required=True,
        metavar="ID",
        help="File id to file into the project (repeatable)",
    )
    project.add_argument(
        "--project-id",
        required=True,
        metavar="PROJECT_ID",
        help="Target project id",
    )
    project.add_argument(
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
    """Dispatch a ``file`` action. Registered as ``COMMANDS['file']``."""
    action = getattr(args, "file_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "read":
            return _run_read(args, config, api, out)
        if action == "edit":
            return _run_edit(args, config, api, out, in_stream, confirm)
        if action == "export":
            return _run_export(args, config, api, out, in_stream, confirm)
        if action == "project":
            return _run_project(args, config, api, out, in_stream, confirm)
        raise CliError(
            "Choose a file action: list, get, read, edit, export, or project.",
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


def _fetch_metadata(api: ApiClient, file_id: str) -> dict[str, Any]:
    return _payload_dict(api.get(f"{FILES_PATH}/{file_id}"), "file")


def _fetch_content_bytes(api: ApiClient, file_id: str) -> bytes:
    """Read the raw content body through the shared client's transport.

    The content endpoint is not JSON, so it deliberately bypasses the JSON
    decoder. It still uses the ``ApiClient``'s configured base URL, credential,
    and response-to-error translation so there is exactly one HTTP stack.
    """
    http = getattr(api, "_http", None)
    raise_for_status = getattr(api, "_raise_for_status", None)
    if http is None or not callable(raise_for_status):
        raise CliError(
            "This client cannot read raw file content: it has no underlying "
            "HTTP transport to stream bytes from.",
            code="unsupported_client",
        )
    response = http.request("GET", f"{FILES_PATH}/{file_id}/content")
    raise_for_status(response)
    return response.content


def _mime_kind(mime: Any) -> str:
    value = str(mime or "").split(";", 1)[0].strip().lower()
    if not value:
        return "unknown"
    if value.startswith(_TEXT_MIME_PREFIXES) or value in _TEXT_MIME_TYPES:
        return "text"
    if value.startswith(_BINARY_MIME_PREFIXES) or value in _BINARY_MIME_TYPES:
        return "binary"
    return "unknown"


def _binary_refusal(file_id: str, filename: Any, mime: Any) -> CliError:
    label = str(filename or file_id)
    kind = str(mime or "unknown type")
    return CliError(
        f"Refusing to print {label} to the terminal: it is binary ({kind}). "
        f"Save it with: lucent-cli file export {file_id} --output <path>",
        exit_code=1,
        code="binary_content",
    )


def _decode_text(file_id: str, metadata: Mapping[str, Any], content: bytes) -> str:
    """Decode UTF-8 text or refuse, so binary never reaches the terminal."""
    filename = metadata.get("filename")
    mime = metadata.get("mime_type")
    if _mime_kind(mime) == "binary" or b"\x00" in content:
        raise _binary_refusal(file_id, filename, mime)
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        raise _binary_refusal(file_id, filename, mime) from None


def _read_text_file(path: str, stdin: TextIO) -> str:
    if path == "-":
        return stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CliError(
            f"Cannot read content file {path}: {exc}",
            exit_code=2,
            code="read_error",
        ) from exc


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    project_id = getattr(args, "project", None)
    if project_id and getattr(args, "include_archived", False):
        raise CliError(
            "--include-archived does not apply to --project listings; drop it.",
            exit_code=2,
            code="usage",
        )

    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if project_id:
        path = f"{PROJECTS_PATH}/{project_id}/files"
    else:
        path = FILES_PATH
        if getattr(args, "include_archived", False):
            params["include_archived"] = "true"

    payload = _payload_dict(api.get(path, params=params), "file list")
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
                "project_id": project_id,
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    if not items:
        out.write("No files matched.\n")
        return 0

    for index, item in enumerate(items):
        if index:
            out.write("\n")
        marker = "  [new revision]" if item.get("has_unseen_revision") else ""
        out.write(f"{item.get('id')}  {item.get('filename') or '(unnamed)'}{marker}\n")
        display = item.get("display_name")
        if display and display != item.get("filename"):
            out.write(f"  display: {display}\n")
        out.write(
            f"  {item.get('mime_type') or 'unknown type'} · "
            f"{_as_int(item.get('size_bytes'))} bytes · "
            f"rev {_as_int(item.get('current_revision'), 1)} · "
            f"updated {item.get('updated_at') or '?'}\n"
        )

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        parts = ["lucent-cli", "file", "list"]
        if project_id:
            parts += ["--project", str(project_id)]
        if getattr(args, "include_archived", False):
            parts.append("--include-archived")
        parts += ["--limit", str(limit), "--offset", str(next_offset)]
        out.write("\nMore files exist. Next page:\n  " + " ".join(parts) + "\n")
    else:
        out.write("\n")
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    metadata = _fetch_metadata(api, args.file_id)
    if config.json_output:
        _emit(config, {"action": "get", "file": metadata})
        return 0
    _print_metadata(out, metadata)
    return 0


def _print_metadata(out: TextIO, metadata: Mapping[str, Any]) -> None:
    out.write(f"id:          {metadata.get('id')}\n")
    out.write(f"filename:    {metadata.get('filename')}\n")
    if metadata.get("display_name"):
        out.write(f"display:     {metadata.get('display_name')}\n")
    out.write(f"mime:        {metadata.get('mime_type')}\n")
    out.write(f"size:        {_as_int(metadata.get('size_bytes'))} bytes\n")
    out.write(f"revision:    {_as_int(metadata.get('current_revision'), 1)}\n")
    out.write(f"created:     {metadata.get('created_at')}\n")
    out.write(f"updated:     {metadata.get('updated_at')}\n")
    if metadata.get("project_id"):
        out.write(f"project:     {metadata.get('project_id')}\n")
    if metadata.get("request_id"):
        out.write(f"request:     {metadata.get('request_id')}\n")
    if metadata.get("task_id"):
        out.write(f"task:        {metadata.get('task_id')}\n")
    if metadata.get("archived_at"):
        out.write(f"archived:    {metadata.get('archived_at')}\n")
    if metadata.get("content_url"):
        out.write(f"content:     {metadata.get('content_url')}\n")
    extra = metadata.get("metadata")
    if isinstance(extra, Mapping) and extra:
        out.write(
            "metadata:\n"
            + "\n".join(
                "  " + line
                for line in json.dumps(
                    dict(extra), indent=2, ensure_ascii=False, sort_keys=True
                ).splitlines()
            )
            + "\n"
        )


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def _run_read(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    metadata = _fetch_metadata(api, args.file_id)
    content = _fetch_content_bytes(api, args.file_id)
    text = _decode_text(args.file_id, metadata, content)

    if config.json_output:
        _emit(config, {"action": "read", "file": metadata, "content": text})
        return 0
    out.write(text)
    if not text.endswith("\n"):
        out.write("\n")
    return 0


# ---------------------------------------------------------------------------
# edit
# ---------------------------------------------------------------------------


def _run_edit(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    if args.content is not None:
        content = str(args.content)
    elif getattr(args, "content_file", None) is not None:
        content = _read_text_file(args.content_file, stdin)
    elif _stdin_is_tty(stdin):
        raise CliError(
            "file edit needs --content or --content-file when stdin is a terminal.",
            exit_code=2,
            code="usage",
        )
    else:
        content = stdin.read()
    if not content.strip():
        raise CliError(
            "New content cannot be empty.",
            exit_code=2,
            code="usage",
        )

    metadata = _fetch_metadata(api, args.file_id)
    filename = metadata.get("filename") or args.file_id
    _require_confirmation(
        f"Edit file {args.file_id} ({filename})? This replaces the current "
        "content and creates a new revision. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; the file was not changed.",
    )

    body: dict[str, Any] = {"content": content, "content_encoding": "utf-8"}
    if args.summary:
        body["change_summary"] = args.summary
    updated = _payload_dict(api.patch(f"{FILES_PATH}/{args.file_id}", json=body), "file edit")

    if config.json_output:
        _emit(config, {"action": "edit", "file": updated})
        return 0
    out.write(
        f"Edited file {updated.get('id') or args.file_id} "
        f"(revision {_as_int(updated.get('current_revision'), 1)}).\n"
    )
    return 0


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def _run_export(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    metadata = _fetch_metadata(api, args.file_id)
    content = _fetch_content_bytes(api, args.file_id)
    filename = metadata.get("filename") or args.file_id
    target = args.output or str(filename)

    if target == "-" and config.json_output:
        raise CliError(
            "--output - writes raw bytes and cannot be combined with --json.",
            exit_code=2,
            code="usage",
        )

    if target == "-":
        buffer = getattr(out, "buffer", None)
        if buffer is None:
            raise CliError(
                "Cannot write raw bytes to this output stream; pass an explicit "
                "--output PATH instead of '-'.",
                exit_code=2,
                code="usage",
            )
        buffer.write(content)
        buffer.flush()
        if config.json_output:
            _emit(
                config,
                {"action": "export", "id": args.file_id, "path": "-",
                 "bytes": len(content), "overwritten": False},
            )
        return 0

    path = Path(target)
    if path.is_dir():
        raise CliError(
            f"{target} is a directory; pass a file path to --output.",
            exit_code=2,
            code="usage",
        )
    overwritten = path.exists()
    if overwritten:
        _require_confirmation(
            f"Overwrite existing file {target}? [y/N] ",
            yes=args.yes,
            config=config,
            out=out,
            stdin=stdin,
            confirm=confirm,
            cancelled="Cancelled; the existing file was not overwritten.",
        )
    try:
        path.write_bytes(content)
    except OSError as exc:
        raise CliError(
            f"Cannot write {target}: {exc}",
            exit_code=1,
            code="write_error",
        ) from exc

    if config.json_output:
        _emit(
            config,
            {
                "action": "export",
                "id": args.file_id,
                "path": str(path),
                "bytes": len(content),
                "overwritten": overwritten,
            },
        )
        return 0
    verb = "Overwrote" if overwritten else "Exported"
    out.write(f"{verb} {filename} ({len(content)} bytes) to {path}.\n")
    return 0


# ---------------------------------------------------------------------------
# project
# ---------------------------------------------------------------------------


def _run_project(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> int:
    file_ids = [str(value) for value in args.file_ids]
    project_id = args.project_id
    _require_confirmation(
        f"File {len(file_ids)} file(s) into project {project_id}? This moves them "
        "out of any project they are currently in. [y/N] ",
        yes=args.yes,
        config=config,
        out=out,
        stdin=stdin,
        confirm=confirm,
        cancelled="Cancelled; no files were moved.",
    )
    result = _payload_dict(
        api.post(f"{PROJECTS_PATH}/{project_id}/files", json={"file_ids": file_ids}),
        "file project",
    )
    moved = _as_int(result.get("moved"))
    requested = _as_int(result.get("requested"), len(file_ids))

    if config.json_output:
        _emit(
            config,
            {
                "action": "project",
                "project_id": project_id,
                "file_ids": file_ids,
                "moved": moved,
                "requested": requested,
                "result": result,
            },
        )
        return 0
    out.write(
        f"Filed {moved} of {requested} file(s) into project {project_id}.\n"
    )
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
