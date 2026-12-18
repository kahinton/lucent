"""``lucent-cli agent`` — inspect agent definitions.

The REST surface is ``/api/definitions/agents`` and, for a ``cli``-scoped key,
it is **read-only**: ``CLI_ALLOWED_ROUTES`` in ``lucent/api/deps.py`` admits
``GET /api/definitions/...`` and nothing else, so creating, editing,
approving, or deleting a definition returns 403. This module therefore offers
only ``list`` and ``get`` and does not pretend otherwise.

``get`` is the complete view: it returns the agent's full content plus its
granted skills, managed tools, MCP servers, and hooks. The list endpoint
deliberately omits grants (the API does not join them), so ``list --grants``
enriches each row from ``GET /api/definitions/agents/{id}`` when a caller wants
that column. That is one extra request per row, which is why it is opt-in.

Output is plain text with no ANSI escapes; ``--json`` uses the shared
:func:`lucent.cli.json_envelope` and returns the server's records unchanged.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping
from typing import Any, TextIO
from uuid import UUID

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient, ApiError
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "agent"

AGENTS_PATH = "/api/definitions/agents"

#: The server caps a definitions page at 200 rows.
DEFAULT_LIMIT = 25
MAX_LIMIT = 200

STATUSES = ("proposed", "active", "rejected")

#: Width of the one-line description preview in the list view.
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
            f"expected an agent UUID, got {value!r}"
        ) from None


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``agent`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Inspect agent definitions",
        description=(
            "Inspect agent definitions. Read-only: a CLI key cannot create, "
            "edit, approve, or delete a definition."
        ),
    )
    actions = parser.add_subparsers(dest="agent_command", metavar="ACTION", required=True)

    listing = actions.add_parser(
        "list",
        help="List agent definitions",
        description="List agent definitions with their status and scope.",
    )
    listing.add_argument(
        "--status",
        choices=STATUSES,
        metavar="STATUS",
        help=f"Only definitions with this status: {', '.join(STATUSES)}",
    )
    listing.add_argument(
        "--limit",
        type=_limit,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=f"Maximum definitions to show (default: {DEFAULT_LIMIT}, max: {MAX_LIMIT})",
    )
    listing.add_argument(
        "--offset",
        type=_offset,
        default=0,
        metavar="N",
        help="Number of definitions to skip (default: 0)",
    )
    listing.add_argument(
        "--grants",
        action="store_true",
        help=(
            "Also fetch each agent's granted skills, tools, MCP servers, and "
            "hooks (one extra request per row)"
        ),
    )

    get = actions.add_parser(
        "get",
        help="Show one agent definition with its full content and grants",
        description=(
            "Show one agent definition: content, status, scope, timestamps, and "
            "the skills, tools, MCP servers, and hooks granted to it."
        ),
    )
    get.add_argument("agent_id", metavar="AGENT_ID", help="Agent UUID")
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
    """Dispatch an ``agent`` action. Registered as ``COMMANDS['agent']``.

    ``stdin``, ``stdout``, and ``confirm`` are injection points for tests; the
    entrypoint passes only the parsed namespace and the resolved config.
    """
    action = getattr(args, "agent_command", None)
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        raise CliError(
            "Choose an agent action: list or get.",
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


def _names(record: Mapping[str, Any], *keys: str) -> list[str]:
    """Collect names from an array of strings or an array of objects.

    The REST API returns ``*_names`` arrays on a detail read; a grants
    endpoint would return objects. Both shapes are accepted so the renderer
    does not depend on which one the build provides.
    """
    for key in keys:
        value = record.get(key)
        if not isinstance(value, list):
            continue
        names: list[str] = []
        for entry in value:
            if isinstance(entry, str):
                names.append(entry)
            elif isinstance(entry, Mapping) and entry.get("name"):
                names.append(str(entry["name"]))
        return names
    return []


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    params: dict[str, Any] = {"limit": args.limit, "offset": args.offset}
    if getattr(args, "status", None):
        params["status"] = args.status

    payload = _payload_dict(api.get(AGENTS_PATH, params=params), "agent list")
    items = _items(payload)

    if getattr(args, "grants", False):
        for item in items:
            item["grants"] = _fetch_grants(api, item)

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
                "grants_included": bool(getattr(args, "grants", False)),
            },
        )
        return 0

    if not items:
        out.write("No agent definitions matched.\n")
        return 0

    for index, agent in enumerate(items):
        if index:
            out.write("\n")
        out.write(
            f"{_short(agent.get('id'))}  "
            f"{str(agent.get('status') or '?'):<10}  "
            f"{str(agent.get('scope') or '-'):<10}  "
            f"{agent.get('name') or '(unnamed)'}\n"
        )
        if agent.get("description"):
            out.write("  " + _preview(agent.get("description")) + "\n")
        grants = agent.get("grants")
        if isinstance(grants, Mapping):
            _print_grants(out, grants, indent="  ")
        elif not getattr(args, "grants", False):
            out.write(
                "  grants: not listed — use `lucent-cli agent get "
                f"{agent.get('id')}` or pass --grants\n"
            )

    out.write(f"\nShowing {len(items)} of {total} (offset {offset}).")
    next_offset = offset + len(items)
    if has_more or next_offset < total:
        out.write(
            "\nMore definitions exist. Next page:\n  "
            f"lucent-cli agent list --offset {next_offset}"
        )
        if getattr(args, "status", None):
            out.write(f" --status {args.status}")
        out.write("\n")
    else:
        out.write("\n")
    return 0


def _fetch_grants(api: ApiClient, agent: Mapping[str, Any]) -> dict[str, Any] | None:
    agent_id = agent.get("id")
    if not agent_id:
        return None
    try:
        detail = _payload_dict(api.get(f"{AGENTS_PATH}/{agent_id}"), "agent detail")
    except ApiError:
        # A grants enrichment is best-effort; the row itself is still useful.
        return None
    return {
        "skills": _names(detail, "skill_names", "skills"),
        "tools": _names(detail, "tool_names", "managed_tools"),
        "mcp_servers": _names(detail, "mcp_server_names", "mcp_servers"),
        "hooks": _names(detail, "hook_names", "hooks"),
    }


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    agent = _payload_dict(api.get(f"{AGENTS_PATH}/{args.agent_id}"), "agent")

    if config.json_output:
        _emit(config, {"action": "get", "agent": agent})
        return 0

    _print_agent(out, agent)
    return 0


def _print_agent(out: TextIO, agent: Mapping[str, Any]) -> None:
    out.write(f"id:          {agent.get('id')}\n")
    out.write(f"name:        {agent.get('name')}\n")
    out.write(f"status:      {agent.get('status')}\n")
    out.write(f"scope:       {agent.get('scope')}\n")
    if agent.get("owner_user_id"):
        out.write(f"owner:       {agent.get('owner_user_id')}\n")
    if agent.get("created_by"):
        out.write(f"created by:  {agent.get('created_by')}\n")
    out.write(f"created:     {agent.get('created_at')}\n")
    out.write(f"updated:     {agent.get('updated_at')}\n")
    if agent.get("approved_at"):
        out.write(f"approved:    {agent.get('approved_at')}\n")

    if agent.get("description"):
        out.write("\ndescription:\n")
        out.write("\n".join("  " + line for line in str(agent["description"]).splitlines()))
        out.write("\n")

    _print_grants(
        out,
        {
            "skills": _names(agent, "skill_names", "skills"),
            "tools": _names(agent, "tool_names", "managed_tools"),
            "mcp_servers": _names(agent, "mcp_server_names", "mcp_servers"),
            "hooks": _names(agent, "hook_names", "hooks"),
        },
        indent="",
    )

    content = agent.get("content")
    out.write("\ncontent:\n")
    if content:
        out.write("\n".join("  " + line for line in str(content).splitlines()) + "\n")
    else:
        out.write("  (no content recorded)\n")


def _print_grants(out: TextIO, grants: Mapping[str, Any], *, indent: str) -> None:
    labels = (
        ("skills", "skills"),
        ("tools", "tools"),
        ("mcp_servers", "MCP servers"),
        ("hooks", "hooks"),
    )
    any_grants = False
    for key, label in labels:
        names = grants.get(key) or []
        if not names:
            continue
        any_grants = True
        out.write(f"{indent}{label}: {', '.join(str(name) for name in names)}\n")
    if indent and not any_grants:
        out.write(f"{indent}grants: none\n")


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
