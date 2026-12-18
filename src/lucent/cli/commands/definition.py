"""``lucent-cli definition`` — the definition review queue and decisions.

The UI's ``/definitions`` page has a "proposals" tab that aggregates pending
proposals across kinds. ``GET /api/definitions/proposals`` serves the same
data: agents, skills, hooks, managed tools, and MCP servers (hooks and tools
include ``owner_approved`` rows that still need an administrator). The list
route is already admitted to a ``cli``-scoped key.

The review *decision* surface is narrower. ``CLI_ALLOWED_ROUTES`` admits
``POST /api/definitions/{agents,skills,hooks}/{id}/{approve,reject}`` and
nothing else: MCP-server and managed-tool approval remain administrative and
are refused with a 403 that names the ``cli`` scope. ``approve`` and
``reject`` here therefore accept only the three kinds a terminal user can
actually decide. RBAC still runs inside each handler, so a member key can be
refused even on an admitted kind.

This group exists so the terminal can see and clear the queue without a
browser. It is not a definition editor: create/update/delete stay off the CLI
surface.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from typing import Any, TextIO

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "definition"

DEFINITIONS_PATH = "/api/definitions"
PROPOSALS_PATH = "/api/definitions/proposals"

#: Proposals payload key -> human label. Ordered as the UI presents them.
PROPOSAL_KINDS: tuple[tuple[str, str], ...] = (
    ("agents", "agents"),
    ("skills", "skills"),
    ("hooks", "hooks"),
    ("mcp_servers", "mcp-servers"),
    ("managed_tools", "tools"),
)

#: The only kinds a cli-scoped key is allowed to approve or reject.
DIRECTIONS = ("agents", "skills", "hooks")

PREVIEW_CHARS = 160


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _kind_label(key: str) -> str:
    for payload_key, label in PROPOSAL_KINDS:
        if payload_key == key:
            return label
    return key


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``definition`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Review pending definition proposals",
        description=(
            "Show the pending definition proposals across every kind, and "
            "approve or reject a proposed agent, skill, or hook."
        ),
    )
    actions = parser.add_subparsers(
        dest="definition_command", metavar="ACTION", required=True
    )

    proposals = actions.add_parser(
        "proposals",
        help="List pending definition proposals across kinds",
        description=(
            "List pending definitions: agents, skills, hooks, managed tools, "
            "and MCP servers. Mirrors the UI's proposals queue."
        ),
    )
    proposals.add_argument(
        "--kind",
        choices=[label for _key, label in PROPOSAL_KINDS],
        metavar="KIND",
        help=(
            "Only this kind: "
            + ", ".join(label for _key, label in PROPOSAL_KINDS)
        ),
    )

    approve = actions.add_parser(
        "approve",
        help="Approve a proposed agent, skill, or hook",
        description="Approve a proposed definition (agents, skills, or hooks).",
    )
    approve.add_argument(
        "kind",
        choices=DIRECTIONS,
        metavar="KIND",
        help=f"Definition kind: {', '.join(DIRECTIONS)}",
    )
    approve.add_argument("definition_id", metavar="ID", help="Definition UUID")

    reject = actions.add_parser(
        "reject",
        help="Reject a proposed agent, skill, or hook",
        description="Reject a proposed definition (agents, skills, or hooks).",
    )
    reject.add_argument(
        "kind",
        choices=DIRECTIONS,
        metavar="KIND",
        help=f"Definition kind: {', '.join(DIRECTIONS)}",
    )
    reject.add_argument("definition_id", metavar="ID", help="Definition UUID")
    reject.add_argument(
        "--reason",
        required=True,
        metavar="TEXT",
        help="Why the proposal is rejected (required)",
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
    stdout: TextIO | None = None,
) -> int:
    """Dispatch a ``definition`` action. Registered as ``COMMANDS['definition']``."""
    action = getattr(args, "definition_command", None)
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "proposals":
            return _run_proposals(args, config, api, out)
        if action == "approve":
            return _run_decision(args, config, api, out, decision="approve")
        if action == "reject":
            return _run_decision(args, config, api, out, decision="reject")
        raise CliError(
            "Choose a definition action: proposals, approve, or reject.",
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


def _rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(row) for row in value if isinstance(row, Mapping)]


# ---------------------------------------------------------------------------
# proposals
# ---------------------------------------------------------------------------


def _run_proposals(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    payload = _payload_dict(api.get(PROPOSALS_PATH), "definition proposals")

    selected: list[tuple[str, list[dict[str, Any]]]] = []
    wanted = getattr(args, "kind", None)
    for key, label in PROPOSAL_KINDS:
        if wanted is not None and wanted != label:
            continue
        selected.append((label, _rows(payload.get(key))))

    total = sum(len(rows) for _label, rows in selected)
    reported_total = _as_int(payload.get("total"), total)

    if config.json_output:
        _emit(
            config,
            {
                "action": "proposals",
                "kinds": {
                    label: rows for label, rows in selected
                },
                "total": total,
                "reported_total": reported_total,
                "filtered": wanted is not None,
            },
        )
        return 0

    if not any(rows for _label, rows in selected):
        if wanted is not None:
            out.write(f"No pending {wanted} proposals.\n")
        else:
            out.write("No pending definition proposals.\n")
        return 0

    header = f"Pending {wanted} proposals" if wanted else "Pending definition proposals"
    out.write(f"{header}: {total}\n")
    for label, rows in selected:
        if not rows:
            continue
        out.write(f"\n{label} ({len(rows)})\n")
        for row in rows:
            out.write(
                f"  {_short(row.get('id'))}  "
                f"{str(row.get('status') or '?'):<14}  "
                f"{row.get('name') or '(unnamed)'}\n"
            )
            if row.get("proposal_reason"):
                out.write("    " + _preview(row.get("proposal_reason")) + "\n")
            if row.get("description"):
                out.write("    " + _preview(row.get("description")) + "\n")

    out.write(
        "\nDecide with: lucent-cli definition approve|reject "
        "{agents|skills|hooks} ID\n"
        "MCP-server and tool proposals need an administrator in the web UI.\n"
    )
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
    kind = args.kind
    definition_id = args.definition_id
    path = f"{DEFINITIONS_PATH}/{kind}/{definition_id}/{decision}"

    if decision == "reject":
        reason = str(getattr(args, "reason", "") or "").strip()
        if not reason:
            raise CliError(
                "A non-empty rejection reason is required.",
                exit_code=2,
                code="usage",
            )
        record = api.post(path, json={"reason": reason})
    else:
        record = api.post(path)

    payload = _payload_dict(record, f"{kind} {decision}")

    if config.json_output:
        _emit(
            config,
            {"action": decision, "kind": kind, "definition": payload},
        )
        return 0

    verb = "Approved" if decision == "approve" else "Rejected"
    out.write(
        f"{verb} {kind[:-1] if kind.endswith('s') else kind} "
        f"{payload.get('id') or definition_id}: "
        f"{payload.get('name') or '(unnamed)'} "
        f"({payload.get('status') or '?'}).\n"
    )
    return 0


COMMANDS = {COMMAND_NAME: run}

__all__ = ["COMMANDS", "add_parser", "run"]
