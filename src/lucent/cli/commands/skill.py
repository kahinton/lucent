"""``lucent-cli skill`` — inspect and search skill definitions.

Skills live under ``/api/definitions/skills``. The ``cli`` key scope admits
``GET`` only on ``/api/definitions/...`` (``CLI_ALLOWED_ROUTES`` in
``lucent/api/deps.py``), so this module is deliberately read-only: create,
edit, approve, and delete all return 403 and are not offered.

The server implements search on the *list* endpoint: one ``search`` query
parameter matched with ``ILIKE`` against a skill's name, description, and
content. ``skill search`` is therefore ``skill list --search`` with a
positional term — there is no separate endpoint and no second query language
to invent.

One honest limitation: the list handler accepts ``status`` and ``search`` but
no paging parameters, so the API always returns its first page (25 rows). When
that page is truncated the footer says so rather than printing a next-page
command the server cannot honor.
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

COMMAND_NAME = "skill"

SKILLS_PATH = "/api/definitions/skills"

STATUSES = ("proposed", "active", "rejected")

PREVIEW_CHARS = 160


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise argparse.ArgumentTypeError(
            f"expected a skill UUID, got {value!r}"
        ) from None


def _add_status_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--status",
        choices=STATUSES,
        metavar="STATUS",
        help=f"Only definitions with this status: {', '.join(STATUSES)}",
    )


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``skill`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect and search skill definitions",
        description=(
            "Inspect skill definitions. Read-only: a CLI key cannot create, "
            "edit, approve, or delete a definition."
        ),
    )
    actions = parser.add_subparsers(dest="skill_command", metavar="ACTION", required=True)

    listing = actions.add_parser(
        "list",
        help="List skill definitions",
        description=(
            "List skill definitions. The API returns its first page (25 rows); "
            "it exposes no paging parameters on this endpoint."
        ),
    )
    _add_status_flag(listing)
    listing.add_argument(
        "--search",
        metavar="TERM",
        help="Match TERM against a skill's name, description, and content",
    )

    search = actions.add_parser(
        "search",
        help="Search skill definitions by name, description, or content",
        description=(
            "Search skill definitions. The server matches the term against the "
            "name, description, and content with a case-insensitive substring."
        ),
    )
    search.add_argument("term", metavar="TERM", help="Text to search for")
    _add_status_flag(search)

    get = actions.add_parser(
        "get",
        help="Show one skill definition with its full content",
        description="Show one skill definition: metadata and the complete content.",
    )
    get.add_argument("skill_id", metavar="SKILL_ID", help="Skill UUID")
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
    """Dispatch a ``skill`` action. Registered as ``COMMANDS['skill']``.

    ``stdin``, ``stdout``, and ``confirm`` are injection points for tests; the
    entrypoint passes only the parsed namespace and the resolved config.
    """
    action = getattr(args, "skill_command", None)
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "search":
            return _run_search(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        raise CliError(
            "Choose a skill action: list, search, or get.",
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


def _list_params(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if getattr(args, "status", None):
        params["status"] = args.status
    query = getattr(args, "search", None) or getattr(args, "term", None)
    if query:
        params["search"] = query
    return params


# ---------------------------------------------------------------------------
# list / search
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    return _list_skills(args, config, api, out, action="list", query=getattr(args, "search", None))


def _run_search(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    return _list_skills(args, config, api, out, action="search", query=args.term)


def _list_skills(
    args: argparse.Namespace,
    config: CliConfig,
    api: ApiClient,
    out: TextIO,
    *,
    action: str,
    query: str | None,
) -> int:
    payload = _payload_dict(
        api.get(SKILLS_PATH, params=_list_params(args)), "skill list"
    )
    items = _items(payload)
    total = _as_int(payload.get("total_count"), len(items))
    offset = _as_int(payload.get("offset"), 0)
    limit = _as_int(payload.get("limit"), 25)
    has_more = bool(payload.get("has_more"))

    if config.json_output:
        data: dict[str, Any] = {
            "action": action,
            "items": items,
            "total_count": total,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
        }
        if query:
            data["query"] = query
        if getattr(args, "status", None):
            data["status"] = args.status
        _emit(config, data)
        return 0

    if not items:
        if query:
            out.write(f"No skills matched {query!r}.\n")
        else:
            out.write("No skill definitions matched.\n")
        return 0

    for index, skill in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"{_short(skill.get('id'))}  "
            f"{str(skill.get('status') or '?'):<10}  "
            f"{str(skill.get('scope') or '-'):<10}  "
            f"{skill.get('name') or '(unnamed)'}\n"
        )
        if skill.get("description"):
            out.write("  " + _preview(skill.get("description")) + "\n")

    out.write(f"\nShowing {len(items)} of {total}.")
    if has_more or offset + len(items) < total:
        out.write(
            "\nMore skills exist, but this server build does not expose paging "
            "on the skill list endpoint.\n"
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
    skill = _payload_dict(api.get(f"{SKILLS_PATH}/{args.skill_id}"), "skill")

    if config.json_output:
        _emit(config, {"action": "get", "skill": skill})
        return 0

    _print_skill(out, skill)
    return 0


def _print_skill(out: TextIO, skill: Mapping[str, Any]) -> None:
    out.write(f"id:          {skill.get('id')}\n")
    out.write(f"name:        {skill.get('name')}\n")
    out.write(f"status:      {skill.get('status')}\n")
    out.write(f"scope:       {skill.get('scope')}\n")
    if skill.get("owner_user_id"):
        out.write(f"owner:       {skill.get('owner_user_id')}\n")
    if skill.get("created_by"):
        out.write(f"created by:  {skill.get('created_by')}\n")
    out.write(f"created:     {skill.get('created_at')}\n")
    out.write(f"updated:     {skill.get('updated_at')}\n")
    if skill.get("approved_at"):
        out.write(f"approved:    {skill.get('approved_at')}\n")

    if skill.get("description"):
        out.write("\ndescription:\n")
        out.write("\n".join("  " + line for line in str(skill["description"]).splitlines()))
        out.write("\n")

    content = skill.get("content")
    out.write("\ncontent:\n")
    if content:
        out.write("\n".join("  " + line for line in str(content).splitlines()) + "\n")
    else:
        out.write("  (no content recorded)\n")


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
