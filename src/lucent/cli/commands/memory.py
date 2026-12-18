"""``lucent-cli memory`` — search, read, and write memories from a terminal.

The command group is a thin client of the memory API, not a second
implementation of it. Two server surfaces carry the whole group:

* ``GET /api/search`` lists and searches. There is no separate list endpoint;
  ``memory list`` is exactly this call with filters and no text query. The
  filters below are the ones the server actually implements, with its own
  semantics: ``tags`` is an array-overlap predicate (a memory matches when it
  carries **any** of the requested tags), ``type`` is a single value,
  ``importance`` is an inclusive range, and ``created_after``/``created_before``
  are inclusive bounds. Nothing here invents AND-of-tags, multi-type, or
  negation, because the server would ignore it.
* ``/api/memories`` is the CRUD surface (``POST``, ``GET {id}``,
  ``PATCH {id}``, ``DELETE {id}``), plus ``GET /api/memories/tags/list`` for
  tag counts.

Three display contracts matter:

* **List and search truncate.** A page shows a one-line preview per memory and
  a footer with the exact command that fetches the next page. ``--full``
  prints each memory's complete received content, but never hides a
  server-side truncation (``content_truncated``) — only ``memory get``
  guarantees the whole record.
* **``get`` never truncates.** One record is shown completely: content,
  metadata, timestamps, and related ids.
* **``delete`` is a soft delete.** It requires confirmation unless ``--yes``,
  and both the prompt and the success line say what soft delete means.

``--json`` emits the shared :func:`lucent.cli.json_envelope`; paginated actions
carry the same envelope the API uses, with ``items`` in place of the server's
``memories`` key: ``items``, ``total_count``, ``offset``, ``limit``,
``has_more``. JSON is never truncated locally — a machine consumer gets the
bytes the server returned, and ``content_truncated`` says when the server cut
them. The content limits the server enforces (12,000 characters for technical
memories, 40,000 for any memory) are checked here first so an oversized write
fails with a readable message instead of an opaque constraint error.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.models.memory import MAX_MEMORY_CONTENT_CHARS
from lucent.models.validation import (
    MEMORY_CONTENT_LIMIT_REMEDY,
    memory_content_char_limit,
)

COMMAND_NAME = "memory"

SEARCH_PATH = "/api/search"
MEMORIES_PATH = "/api/memories"
TAGS_PATH = "/api/memories/tags/list"

MEMORY_TYPES = ("experience", "technical", "procedural", "goal", "individual")

#: Default page size. The search endpoint accepts at most 50 per page.
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
#: The tag-count endpoint accepts at most 100 tags.
DEFAULT_TAG_LIMIT = 50
MAX_TAG_LIMIT = 100

#: How much of a content field the truncated list/search view shows.
PREVIEW_CHARS = 240

ARCHIVED_STAGES = ("archived", "forgotten")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _importance(value: str) -> int:
    """An importance rating, 1-10."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an integer from 1 to 10, got {value!r}"
        ) from None
    if not 1 <= number <= 10:
        raise argparse.ArgumentTypeError(
            f"importance must be between 1 and 10, got {number}"
        )
    return number


def _page_limit(value: str) -> int:
    """A search page size, capped at the server's maximum."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an integer, got {value!r}"
        ) from None
    if not 1 <= number <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(
            f"page size must be between 1 and {MAX_LIMIT}; "
            f"the server caps a search page at {MAX_LIMIT}"
        )
    return number


def _tag_limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an integer, got {value!r}"
        ) from None
    if not 1 <= number <= MAX_TAG_LIMIT:
        raise argparse.ArgumentTypeError(
            f"tag limit must be between 1 and {MAX_TAG_LIMIT}"
        )
    return number


def _offset(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an integer, got {value!r}"
        ) from None
    if number < 0:
        raise argparse.ArgumentTypeError("offset cannot be negative")
    return number


def _iso_datetime(value: str) -> str:
    """Validate an ISO 8601 date or datetime and normalize it."""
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


def _memory_id(value: str) -> str:
    """Validate a memory UUID before it reaches the URL path."""
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise argparse.ArgumentTypeError(
            f"expected a memory UUID, got {value!r}"
        ) from None


def _metadata_arg(value: str) -> dict[str, Any]:
    """Parse ``--metadata`` as a JSON object."""
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"metadata is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError(
            "metadata must be a JSON object, for example '{\"category\": \"devops\"}'"
        )
    return parsed


def _add_filter_args(parser: argparse.ArgumentParser) -> None:
    """Attach the filters ``GET /api/search`` actually implements."""
    parser.add_argument(
        "--type",
        choices=MEMORY_TYPES,
        metavar="TYPE",
        help="Only memories of this type (one type per call)",
    )
    parser.add_argument(
        "--tag",
        dest="tags",
        action="append",
        default=[],
        metavar="TAG",
        help=(
            "Only memories carrying this tag. Repeat to match ANY of the given "
            "tags (the server ORs tags, it does not require all of them)"
        ),
    )
    parser.add_argument(
        "--importance-min",
        type=_importance,
        metavar="N",
        help="Only memories with importance at least N (1-10)",
    )
    parser.add_argument(
        "--importance-max",
        type=_importance,
        metavar="N",
        help="Only memories with importance at most N (1-10)",
    )
    parser.add_argument(
        "--created-after",
        type=_iso_datetime,
        metavar="WHEN",
        help="Only memories created at or after this ISO 8601 date/time",
    )
    parser.add_argument(
        "--created-before",
        type=_iso_datetime,
        metavar="WHEN",
        help="Only memories created at or before this ISO 8601 date/time",
    )
    parser.add_argument(
        "--limit",
        type=_page_limit,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=(
            f"Page size, 1-{MAX_LIMIT} "
            f"(default: {DEFAULT_LIMIT}; the server caps it at {MAX_LIMIT})"
        ),
    )
    parser.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of matches to skip (default: 0)",
    )
    parser.add_argument(
        "--include-archived",
        action="store_true",
        help="Include archived and forgotten memories alongside active ones",
    )


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``memory`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Search, read, and write memories",
        description=(
            "Search, read, and write memories. `list` and `search` page through "
            "the server's search endpoint; `list` applies filters with no text "
            "query, `search` adds one."
        ),
    )
    actions = parser.add_subparsers(
        dest="memory_command", metavar="ACTION", required=True
    )

    list_parser = actions.add_parser(
        "list",
        help="List memories, highest importance first, then newest",
        description=(
            "List memories using the server search endpoint without a text "
            "query. Output is truncated by default; page with --offset and "
            "--limit, or use `memory get <id>` for one complete record."
        ),
    )
    _add_filter_args(list_parser)
    list_parser.add_argument(
        "--full",
        action="store_true",
        help="Print complete content instead of a truncated preview",
    )

    search = actions.add_parser(
        "search",
        help="Full-text search memories with optional filters",
        description=(
            "Search memory content, ranked by the server. Filters are the ones "
            "the server implements; repeated --tag values match ANY of the tags."
        ),
    )
    search.add_argument(
        "query",
        nargs="+",
        metavar="QUERY",
        help="Words to search for (joined with spaces)",
    )
    _add_filter_args(search)
    search.add_argument(
        "--full",
        action="store_true",
        help="Print complete content instead of a truncated preview",
    )

    get = actions.add_parser(
        "get",
        help="Print one memory completely",
        description="Print one memory completely, including metadata and related ids.",
    )
    get.add_argument("memory_id", type=_memory_id, metavar="ID", help="Memory UUID")

    create = actions.add_parser(
        "create",
        help="Create a memory interactively or from flags/stdin",
        description=(
            "Create a memory. On a terminal with no --content or --content-file "
            "it prompts for each field and accepts a multi-line body terminated "
            "by a line containing only '.'. In a script, pass flags and pipe long "
            "content on stdin (or use --content-file)."
        ),
    )
    create.add_argument(
        "--type",
        choices=MEMORY_TYPES,
        metavar="TYPE",
        help="Memory type (prompted interactively; required when piped)",
    )
    source = create.add_mutually_exclusive_group()
    source.add_argument(
        "--content",
        metavar="TEXT",
        help="Memory content (use --content-file or stdin for long text)",
    )
    source.add_argument(
        "--content-file",
        metavar="PATH",
        help='Read content from PATH; "-" reads stdin',
    )
    create.add_argument(
        "--tag",
        dest="tags",
        action="append",
        default=None,
        metavar="TAG",
        help="Tag for categorization; repeat for several",
    )
    create.add_argument(
        "--importance",
        type=_importance,
        metavar="1-10",
        help="Importance rating 1-10 (default: 5)",
    )
    create.add_argument(
        "--metadata",
        type=_metadata_arg,
        metavar="JSON",
        help='Type-specific metadata as a JSON object, e.g. \'{"category": "devops"}\'',
    )
    create.add_argument(
        "--shared",
        action="store_true",
        default=None,
        help="Share the memory with other members of your organization",
    )

    update = actions.add_parser(
        "update",
        help="Update a memory's content, tags, importance, or metadata",
        description=(
            "Update a memory. --tag replaces the entire tag list, matching the "
            "server's PATCH semantics. Content is size-checked against the "
            "memory's own type before the request is sent."
        ),
    )
    update.add_argument("memory_id", type=_memory_id, metavar="ID", help="Memory UUID")
    update_source = update.add_mutually_exclusive_group()
    update_source.add_argument("--content", metavar="TEXT", help="New content")
    update_source.add_argument(
        "--content-file",
        metavar="PATH",
        help='Read new content from PATH; "-" reads stdin',
    )
    update.add_argument(
        "--tag",
        dest="tags",
        action="append",
        default=None,
        metavar="TAG",
        help="Replace all tags with these; repeat for several",
    )
    update.add_argument(
        "--importance",
        type=_importance,
        metavar="1-10",
        help="New importance rating",
    )
    update.add_argument(
        "--metadata",
        type=_metadata_arg,
        metavar="JSON",
        help="Replace metadata with this JSON object",
    )

    delete = actions.add_parser(
        "delete",
        help="Soft-delete a memory (confirmation required)",
        description=(
            "Soft-delete a memory: it is hidden from every query but the row and "
            "its audit history are retained. Asks for confirmation unless --yes."
        ),
    )
    delete.add_argument("memory_id", type=_memory_id, metavar="ID", help="Memory UUID")
    delete.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (required when stdin is not a terminal)",
    )

    tags = actions.add_parser(
        "tags",
        help="List existing tags with usage counts",
        description="List existing tags with usage counts, most used first.",
    )
    tags.add_argument(
        "--type",
        choices=MEMORY_TYPES,
        metavar="TYPE",
        help="Only count tags on memories of this type",
    )
    tags.add_argument(
        "--limit",
        type=_tag_limit,
        default=DEFAULT_TAG_LIMIT,
        metavar="N",
        help=(
            f"Maximum tags to show, 1-{MAX_TAG_LIMIT} "
            f"(default: {DEFAULT_TAG_LIMIT})"
        ),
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
    """Dispatch a ``memory`` action. Registered as ``COMMANDS['memory']``.

    ``stdin``, ``stdout``, and ``confirm`` are injection points for tests; the
    entrypoint passes only the parsed namespace and the resolved config.
    """
    action = getattr(args, "memory_command", None)
    in_stream = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_search(args, config, api, out, action="list")
        if action == "search":
            return _run_search(args, config, api, out, action="search")
        if action == "get":
            return _run_get(args, config, api, out)
        if action == "create":
            return _run_create(args, config, api, out, in_stream)
        if action == "update":
            return _run_update(args, config, api, out, in_stream)
        if action == "delete":
            return _run_delete(args, config, api, out, in_stream, confirm)
        if action == "tags":
            return _run_tags(args, config, api, out)
        raise CliError(
            "Choose a memory action: list, search, get, create, update, delete, or tags.",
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


def _prompt_line(
    label: str, *, stdin: TextIO, out: TextIO, default: str | None = None
) -> str:
    suffix = f" [{default}]" if default else ""
    out.write(f"{label}{suffix}: ")
    out.flush()
    line = stdin.readline()
    if line == "":
        if default is not None:
            return default
        raise CliError(
            "Input ended before the memory was complete.",
            exit_code=2,
            code="cancelled",
        )
    value = line.strip()
    if not value and default is not None:
        return default
    return value


def _prompt_yes_no(question: str, *, stdin: TextIO, out: TextIO) -> bool:
    out.write(question)
    out.flush()
    line = stdin.readline()
    return line.strip().lower() in ("y", "yes")


def _prompt_multiline(*, stdin: TextIO, out: TextIO) -> str:
    out.write("Content (finish with a line containing only '.'):\n")
    out.flush()
    lines: list[str] = []
    while True:
        line = stdin.readline()
        if line == "":
            break
        if line.rstrip("\n") == ".":
            break
        lines.append(line)
    return "".join(lines).rstrip("\n")


def _parse_metadata_text(text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise CliError(
            f"metadata is not valid JSON: {exc}",
            exit_code=2,
            code="invalid_input",
        ) from None
    if not isinstance(parsed, dict):
        raise CliError(
            'metadata must be a JSON object, for example {"category": "devops"}.',
            exit_code=2,
            code="invalid_input",
        )
    return parsed


def _check_content_size(memory_type: str, content: str) -> None:
    """Reject over-limit content with the server's own caps, before sending it."""
    limit = memory_content_char_limit(memory_type)
    if len(content) <= limit:
        return
    if memory_type == "technical":
        detail = (
            f"technical memory content is {len(content):,} characters, over the "
            f"{limit:,}-character limit for technical memories (every memory is "
            f"capped at {MAX_MEMORY_CONTENT_CHARS:,} characters)."
        )
    else:
        detail = (
            f"memory content is {len(content):,} characters, over the "
            f"{MAX_MEMORY_CONTENT_CHARS:,}-character limit for any memory."
        )
    raise CliError(
        f"{detail} {MEMORY_CONTENT_LIMIT_REMEDY}",
        exit_code=2,
        code="content_too_large",
    )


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


def _query_text(args: argparse.Namespace) -> str | None:
    query = getattr(args, "query", None)
    if isinstance(query, str):
        text = query.strip()
        return text or None
    if isinstance(query, Sequence):
        text = " ".join(str(part) for part in query).strip()
        return text or None
    return None


def _search_params(args: argparse.Namespace, *, query: str | None) -> dict[str, Any]:
    """Build the query string for ``GET /api/search``.

    Repeated ``tags`` values become repeated query parameters, which the server
    evaluates with array overlap (ANY-of, never ALL-of).
    """
    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if query:
        params["query"] = query
    if getattr(args, "type", None):
        params["type"] = args.type
    tags = [str(tag) for tag in (getattr(args, "tags", None) or []) if str(tag)]
    if tags:
        params["tags"] = tags
    if getattr(args, "importance_min", None) is not None:
        params["importance_min"] = args.importance_min
    if getattr(args, "importance_max", None) is not None:
        params["importance_max"] = args.importance_max
    if getattr(args, "created_after", None):
        params["created_after"] = args.created_after
    if getattr(args, "created_before", None):
        params["created_before"] = args.created_before
    if getattr(args, "include_archived", False):
        # Send the literal the server parses; httpx would also encode a bool,
        # but an explicit string keeps the wire format visible in tests.
        params["include_archived"] = "true"
    return params


def _page(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int, int, bool]:
    raw = payload.get("memories")
    if not isinstance(raw, list):
        raise CliError(
            "The server's search response is missing the 'memories' list.",
            code="bad_response",
        )
    items = [dict(item) for item in raw if isinstance(item, Mapping)]
    return (
        items,
        _as_int(payload.get("total_count"), len(items)),
        _as_int(payload.get("offset"), 0),
        _as_int(payload.get("limit"), len(items)),
        bool(payload.get("has_more")),
    )


def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return collapsed[:cut].rstrip() + "…"


def _indented(text: str) -> str:
    return "\n".join("  " + line for line in str(text).splitlines())


def _format_summary(memory: Mapping[str, Any], *, full: bool) -> str:
    memory_id = str(memory.get("id") or "?")
    memory_type = str(memory.get("type") or "?")
    header = f"{memory_id}  {memory_type}  importance {memory.get('importance', '?')}"

    stage = memory.get("lifecycle_stage")
    if isinstance(stage, str) and stage in ARCHIVED_STAGES:
        header += f"  [{stage}]"
    score = memory.get("similarity_score")
    if isinstance(score, (int, float)):
        header += f"  relevance {float(score):.2f}"

    lines = [header]
    content = str(memory.get("content") or "")
    lines.append(_indented(content) if full else "  " + _preview(content))
    if memory.get("content_truncated"):
        lines.append(
            "  (content truncated by the server; "
            f"`lucent-cli memory get {memory_id}` shows the whole record)"
        )
    tags = memory.get("tags") or []
    if isinstance(tags, list) and tags:
        lines.append("  tags: " + ", ".join(str(tag) for tag in tags))
    return "\n".join(lines)


def _page_command(
    action: str,
    query: str | None,
    args: argparse.Namespace,
    next_offset: int,
) -> str:
    parts = ["lucent-cli", "memory", action]
    if action == "search" and query:
        parts.append(shlex.quote(query))
    if getattr(args, "type", None):
        parts += ["--type", args.type]
    for tag in getattr(args, "tags", None) or []:
        parts += ["--tag", shlex.quote(str(tag))]
    if getattr(args, "importance_min", None) is not None:
        parts += ["--importance-min", str(args.importance_min)]
    if getattr(args, "importance_max", None) is not None:
        parts += ["--importance-max", str(args.importance_max)]
    if getattr(args, "created_after", None):
        parts += ["--created-after", args.created_after]
    if getattr(args, "created_before", None):
        parts += ["--created-before", args.created_before]
    parts += ["--limit", str(args.limit), "--offset", str(next_offset)]
    if getattr(args, "include_archived", False):
        parts.append("--include-archived")
    if getattr(args, "full", False):
        parts.append("--full")
    return " ".join(parts)


def _print_results(
    out: TextIO,
    items: list[dict[str, Any]],
    *,
    total: int,
    offset: int,
    has_more: bool,
    action: str,
    query: str | None,
    args: argparse.Namespace,
) -> None:
    if not items:
        if total:
            out.write(f"No memories at offset {offset} (total: {total}).\n")
        else:
            out.write("No memories matched.\n")
        return

    full = bool(getattr(args, "full", False))
    for index, memory in enumerate(items):
        if index:
            out.write("\n")
        out.write(_format_summary(memory, full=full) + "\n")

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        out.write("\nMore results exist. Next page:\n")
        out.write(f"  {_page_command(action, query, args, next_offset)}\n")
    else:
        out.write("\n")


# ---------------------------------------------------------------------------
# list / search
# ---------------------------------------------------------------------------


def _run_search(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    *,
    action: str,
) -> int:
    query = _query_text(args) if action == "search" else None
    payload = _payload_dict(
        api.get(SEARCH_PATH, params=_search_params(args, query=query)),
        f"memory {action}",
    )
    items, total, offset, limit, has_more = _page(payload)

    if config.json_output:
        _emit(
            config,
            {
                "action": action,
                "query": query,
                "items": items,
                "total_count": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
            },
        )
        return 0

    _print_results(
        out,
        items,
        total=total,
        offset=offset,
        has_more=has_more,
        action=action,
        query=query,
        args=args,
    )
    return 0


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    memory = _payload_dict(
        api.get(f"{MEMORIES_PATH}/{args.memory_id}"), "memory"
    )
    if config.json_output:
        _emit(config, {"action": "get", "memory": memory})
        return 0

    _print_detail(out, memory)
    return 0


def _print_detail(out: TextIO, memory: Mapping[str, Any]) -> None:
    out.write(f"id:          {memory.get('id')}\n")
    out.write(f"type:        {memory.get('type')}\n")
    out.write(f"importance:  {memory.get('importance')}\n")
    out.write(f"username:    {memory.get('username')}\n")
    out.write(f"created:     {memory.get('created_at')}\n")
    out.write(f"updated:     {memory.get('updated_at')}\n")
    stage = memory.get("lifecycle_stage")
    if stage:
        out.write(f"lifecycle:   {stage}\n")

    last_access = memory.get("last_accessed_at") or "never"
    access_count = _as_int(memory.get("access_count"))
    out.write(
        f"accessed:    {access_count} "
        f"time{'s' if access_count != 1 else ''}, last {last_access}\n"
    )
    if memory.get("deleted_at"):
        out.write(f"deleted:     {memory.get('deleted_at')}\n")

    tags = memory.get("tags") or []
    out.write("tags:        " + (", ".join(str(tag) for tag in tags) if tags else "(none)") + "\n")

    related = memory.get("related_memory_ids") or []
    if related:
        out.write("related:\n")
        for related_id in related:
            out.write(f"  - {related_id}\n")
    else:
        out.write("related:     (none)\n")

    metadata = memory.get("metadata")
    if isinstance(metadata, Mapping) and metadata:
        out.write("metadata:\n")
        out.write(
            json.dumps(dict(metadata), indent=2, ensure_ascii=False, sort_keys=True)
            + "\n"
        )
    else:
        out.write("metadata:    (none)\n")

    content = str(memory.get("content") or "")
    out.write("\ncontent:\n")
    out.write(content)
    if not content.endswith("\n"):
        out.write("\n")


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
    body = _create_body(args, config, out, stdin)
    memory = _payload_dict(
        api.post(MEMORIES_PATH, json=body), "memory"
    )

    if config.json_output:
        _emit(config, {"action": "create", "memory": memory})
        return 0

    shared = " shared with your organization" if body["shared"] else ""
    out.write(
        f"Created memory {memory.get('id')} "
        f"({body['type']}, importance {body['importance']}{shared}).\n"
    )
    return 0


def _create_body(
    args: argparse.Namespace,
    config: CliConfig,
    out: TextIO,
    stdin: TextIO,
) -> dict[str, Any]:
    interactive = (
        _stdin_is_tty(stdin)
        and args.content is None
        and args.content_file is None
    )
    prompts = _prompt_stream(config, out) if interactive else out

    memory_type = args.type
    if memory_type is None:
        if not interactive:
            raise CliError(
                "memory create needs --type when input is not interactive.",
                exit_code=2,
                code="usage",
            )
        memory_type = _prompt_line(
            "Type (experience/technical/procedural/goal/individual)",
            stdin=stdin,
            out=prompts,
            default="experience",
        ).lower()
        if memory_type not in MEMORY_TYPES:
            raise CliError(
                f"'{memory_type}' is not a memory type; choose one of: "
                f"{', '.join(MEMORY_TYPES)}.",
                exit_code=2,
                code="invalid_input",
            )

    content = _read_content(args, stdin, prompts if interactive else None)
    if not content.strip():
        raise CliError(
            "Memory content cannot be empty. Provide --content, --content-file, "
            "pipe text on stdin, or run interactively.",
            exit_code=2,
            code="usage",
        )
    _check_content_size(memory_type, content)

    tags: list[str] = list(args.tags) if args.tags is not None else []
    importance = args.importance
    metadata = args.metadata
    shared = bool(args.shared)

    if interactive:
        if args.tags is None:
            tags = _prompt_tags(stdin=stdin, out=prompts)
        if importance is None:
            importance = _prompt_importance(stdin=stdin, out=prompts)
        if metadata is None:
            metadata = _prompt_metadata(stdin=stdin, out=prompts)
        if args.shared is None:
            shared = _prompt_yes_no(
                "Share with your organization? [y/N] ", stdin=stdin, out=prompts
            )
    elif importance is None:
        importance = 5

    body: dict[str, Any] = {
        "type": memory_type,
        "content": content,
        "importance": importance,
        "shared": shared,
    }
    if tags:
        body["tags"] = tags
    if metadata is not None:
        body["metadata"] = metadata
    return body


def _read_content(
    args: argparse.Namespace,
    stdin: TextIO,
    interactive_out: TextIO | None,
) -> str:
    if args.content is not None:
        return str(args.content).rstrip("\n")
    if getattr(args, "content_file", None) is not None:
        return _read_text_file(args.content_file, stdin).rstrip("\n")
    if interactive_out is not None:
        return _prompt_multiline(stdin=stdin, out=interactive_out)
    return stdin.read().rstrip("\n")


def _prompt_tags(*, stdin: TextIO, out: TextIO) -> list[str]:
    raw = _prompt_line(
        "Tags (comma separated)", stdin=stdin, out=out, default=""
    )
    return [part.strip() for part in raw.split(",") if part.strip()]


def _prompt_importance(*, stdin: TextIO, out: TextIO) -> int:
    raw = _prompt_line("Importance (1-10)", stdin=stdin, out=out, default="5")
    try:
        value = int(raw)
    except ValueError:
        raise CliError(
            f"importance must be an integer from 1 to 10, got {raw!r}.",
            exit_code=2,
            code="invalid_input",
        ) from None
    if not 1 <= value <= 10:
        raise CliError(
            f"importance must be between 1 and 10, got {value}.",
            exit_code=2,
            code="invalid_input",
        )
    return value


def _prompt_metadata(*, stdin: TextIO, out: TextIO) -> dict[str, Any] | None:
    raw = _prompt_line(
        "Metadata (JSON object, optional)", stdin=stdin, out=out, default=""
    )
    return _parse_metadata_text(raw) if raw else None


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def _run_update(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    stdin: TextIO,
) -> int:
    changes: dict[str, Any] = {}
    if args.content is not None or getattr(args, "content_file", None) is not None:
        content = _read_content(args, stdin, None)
        if not content.strip():
            raise CliError(
                "New content cannot be empty.",
                exit_code=2,
                code="usage",
            )
        # The limit depends on the memory's type, which PATCH cannot change, so
        # the current record is the authority for the check.
        current = _payload_dict(
            api.get(f"{MEMORIES_PATH}/{args.memory_id}"), "memory"
        )
        current_type = str(current.get("type") or "experience")
        _check_content_size(current_type, content)
        changes["content"] = content

    if args.tags is not None:
        changes["tags"] = [str(tag) for tag in args.tags if str(tag)]
    if args.importance is not None:
        changes["importance"] = args.importance
    if args.metadata is not None:
        changes["metadata"] = args.metadata

    if not changes:
        raise CliError(
            "Nothing to update: pass --content, --content-file, --tag, "
            "--importance, or --metadata.",
            exit_code=2,
            code="usage",
        )

    memory = _payload_dict(
        api.patch(f"{MEMORIES_PATH}/{args.memory_id}", json=changes), "memory"
    )
    if config.json_output:
        _emit(config, {"action": "update", "memory": memory})
        return 0
    out.write(
        f"Updated memory {memory.get('id')} ({', '.join(sorted(changes))}).\n"
    )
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
    if not args.yes:
        _confirm_delete(args.memory_id, config, out, stdin, confirm)

    api.delete(f"{MEMORIES_PATH}/{args.memory_id}")

    if config.json_output:
        _emit(
            config,
            {
                "action": "delete",
                "id": args.memory_id,
                "deleted": True,
                "soft_delete": True,
            },
        )
        return 0

    out.write(
        f"Deleted memory {args.memory_id} "
        "(soft delete: hidden from queries, retained in the database).\n"
    )
    return 0


def _confirm_delete(
    memory_id: str,
    config: CliConfig,
    out: TextIO,
    stdin: TextIO,
    confirm: Callable[[str], bool] | None,
) -> None:
    question = (
        f"Soft-delete memory {memory_id}? It is hidden from every query but the "
        "row and its audit history are retained. [y/N] "
    )
    if confirm is not None:
        approved = bool(confirm(question))
    elif not _stdin_is_tty(stdin):
        # Reading a piped stdin here would silently consume data meant for
        # something else, or hang a script waiting for a prompt it cannot see.
        raise CliError(
            "Refusing to delete without confirmation: stdin is not a terminal. "
            "Pass --yes to confirm the soft delete.",
            exit_code=2,
            code="confirmation_required",
        )
    else:
        approved = _prompt_yes_no(
            question, stdin=stdin, out=_prompt_stream(config, out)
        )

    if not approved:
        raise CliError(
            "Cancelled; the memory was not deleted.",
            exit_code=1,
            code="cancelled",
        )


# ---------------------------------------------------------------------------
# tags
# ---------------------------------------------------------------------------


def _run_tags(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {"limit": args.limit}
    if getattr(args, "type", None):
        params["type"] = args.type

    payload = _payload_dict(api.get(TAGS_PATH, params=params), "memory tags")
    raw = payload.get("tags")
    if not isinstance(raw, list):
        raise CliError(
            "The server's tag response is missing the 'tags' list.",
            code="bad_response",
        )
    items = [
        {"tag": str(item.get("tag")), "count": _as_int(item.get("count"))}
        for item in raw
        if isinstance(item, Mapping) and item.get("tag")
    ]
    total = _as_int(payload.get("total_count"), len(items))

    if config.json_output:
        _emit(
            config,
            {
                "action": "tags",
                "items": items,
                "total_count": total,
                "offset": 0,
                "limit": args.limit,
                "has_more": total > len(items),
            },
        )
        return 0

    if not items:
        out.write("No tags yet.\n")
        return 0

    width = max(len(str(item["count"])) for item in items)
    for item in items:
        out.write(f"{item['count']:>{width}}  {item['tag']}\n")

    summary = f"\n{len(items)} tag{'s' if len(items) != 1 else ''} shown"
    if len(items) >= args.limit:
        summary += (
            f" (at the --limit cap of {args.limit}; more may exist — raise "
            f"--limit, up to {MAX_TAG_LIMIT})"
        )
    out.write(summary + ".\n")
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = [
    "COMMANDS",
    "PREVIEW_CHARS",
    "add_parser",
    "run",
]
