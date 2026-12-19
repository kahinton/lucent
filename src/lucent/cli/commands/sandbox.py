"""``lucent-cli sandbox`` — inspect the sandbox templates available to you.

This group is a thin, read-only client of the sandbox template REST surface.
Two server reads carry the whole group:

* ``GET /api/sandboxes/templates`` lists the templates cleared for the caller,
  with the shared pagination envelope (``items``, ``total_count``, ``offset``,
  ``limit``, ``has_more``) plus the ``sandboxes_enabled`` and
  ``custom_tooling_enabled`` flags. The server has no status filter, so the
  approved-only default is applied here — to the human view *and* to the
  ``--json`` items, since a proposed template cannot be launched.
* ``GET /api/sandboxes/templates/{id}`` returns one template in full.

Nothing here provisions compute. Sandbox instance creation, template
create/update/delete, the approval decisions, launch, exec, stop, and the live
sandbox instance surface are all deliberately outside the ``cli`` key scope:
a human CLI key must not be able to start or mutate compute. Both routes this
module calls were admitted to ``CLI_ALLOWED_ROUTES`` in
``src/lucent/api/deps.py``; every mutation stays denied there.

**Secrets never cross the terminal.** A template's ``env_vars`` map holds
values (literal or resolved secret references). Human output prints each
variable's *name* with a ``set``/``unset`` marker and never the value; the
``--json`` payload replaces the map with name -> marker for the same reason.
This follows the ``webhook_secret`` precedent in the workflow command module,
where credential material is stripped from every read path and only its
existence is reported.

A 403 is classified rather than assumed: an allowlist gap is reported as a
``cli``-scope problem naming ``CLI_ALLOWED_ROUTES`` (and, for a read route,
the likelihood that the running server predates the allowlist change), while
an owner/admin denial is reported as a role problem and never mislabeled as a
scope gap.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from typing import Any, TextIO
from uuid import UUID

from lucent.cli import emit_json, json_envelope
from lucent.cli.client import ApiClient, ApiError, ApiScopeError
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

COMMAND_NAME = "sandbox"

TEMPLATES_PATH = "/api/sandboxes/templates"

APPROVED = "approved"

#: Column widths for the list view. Long values are clipped, not wrapped.
NAME_WIDTH = 30
IMAGE_WIDTH = 26
NETWORK_WIDTH = 9

#: Role/ownership words a 403 detail uses when the denial is about *who* the
#: caller is, not *which route* a key may reach. Kept apart from the scope case
#: so the two are never conflated.
_ROLE_WORDS = ("owner", "admin", "role", "permission")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``sandbox`` group and its actions to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="List and inspect sandbox templates",
        description=(
            "List and inspect the sandbox templates available to this key. "
            "Read-only: creating, launching, approving, or deleting templates "
            "and sandbox instances is not part of the CLI surface."
        ),
    )
    actions = parser.add_subparsers(dest="sandbox_command", metavar="ACTION", required=True)

    listing = actions.add_parser(
        "list",
        help="List approved sandbox templates",
        description=(
            "List the sandbox templates cleared for this key. Only approved "
            "templates are shown by default; --all includes proposed and "
            "rejected ones. Environment variable values are never printed."
        ),
    )
    listing.add_argument(
        "--all",
        action="store_true",
        help="Include proposed and rejected templates (default: approved only)",
    )

    get = actions.add_parser(
        "get",
        help="Show one sandbox template in full",
        description=(
            "Show one sandbox template by name or id: image, network, limits, "
            "timeout, setup commands, and environment variable names with a "
            "set/unset marker. Values are never printed."
        ),
    )
    get.add_argument(
        "template",
        metavar="NAME|ID",
        help="Template name, or its UUID",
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
    """Dispatch a ``sandbox`` action. Registered as ``COMMANDS['sandbox']``.

    ``client`` and ``stdout`` are injection points for tests; the entrypoint
    passes only the parsed namespace and the resolved config.
    """
    action = getattr(args, "sandbox_command", None)
    out = sys.stdout if stdout is None else stdout
    owns_client = client is None
    api = client if client is not None else ApiClient(config)
    try:
        if action == "list":
            return _run_list(args, config, api, out)
        if action == "get":
            return _run_get(args, config, api, out)
        raise CliError(
            "Choose a sandbox action: list or get.",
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
        "key is confined by CLI_ALLOWED_ROUTES in src/lucent/api/deps.py. The "
        "sandbox template reads (`sandbox list`, `sandbox get`) are admitted; "
        "every sandbox mutation stays excluded on purpose, because a human CLI "
        "key must not start or change compute. If this was a template read, the "
        "running server may predate the allowlist change and need a restart. "
        f"Server said: {detail or exc}",
        exit_code=1,
        code="scope_gap",
    )


def _api_get(
    api: ApiClient,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    not_found: str | None = None,
) -> Any:
    """One GET with 403 and 404 translated into actionable errors."""
    try:
        return api.get(path, params=params)
    except ApiScopeError as exc:
        raise _classify_403(exc, "GET", path) from exc
    except ApiError as exc:
        if exc.status_code == 404:
            raise CliError(
                not_found or f"Not found: GET {path}.",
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


def _items(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("items")
    if not isinstance(raw, list):
        raise CliError(
            "The server's sandbox template response is missing the 'items' list.",
            code="bad_response",
        )
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _text(value: Any, default: str = "-") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _short(value: Any, width: int = 8) -> str:
    text = _text(value)
    return text if len(text) <= width else text[:width]


def _clip(value: Any, width: int) -> str:
    text = _text(value)
    return text if len(text) <= width else text[: width - 1] + "…"


def _stamp(value: Any) -> str:
    return _text(value)


def _number(value: Any) -> str:
    """Render a numeric limit without a trailing ``.0`` when it is integral."""
    if isinstance(value, bool) or value is None:
        return _text(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _text(value)
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _env_vars_marker(raw: Any) -> dict[str, str]:
    """Map each variable name to ``set``/``unset`` — never the value."""
    if not isinstance(raw, Mapping):
        return {}
    marked: dict[str, str] = {}
    for name, value in raw.items():
        if value is None:
            present = False
        elif isinstance(value, str):
            present = bool(value.strip())
        else:
            present = bool(value)
        marked[str(name)] = "set" if present else "unset"
    return dict(sorted(marked.items()))


def _redact_template(row: Mapping[str, Any]) -> dict[str, Any]:
    """Strip env-var *values* from a template record, keeping only markers.

    Applied to every read path (list and get, human and JSON) so a value can
    never reach the terminal or a pipeline. Mirrors
    :func:`lucent.cli.commands.workflow._sanitize_workflow`.
    """
    data = dict(row)
    data["env_vars"] = _env_vars_marker(data.get("env_vars"))
    return data


def _approved(item: Mapping[str, Any]) -> bool:
    return _text(item.get("status"), "").lower() == APPROVED


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _run_list(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    payload = _payload_dict(
        _api_get(
            api,
            TEMPLATES_PATH,
            not_found="The server has no sandbox template list endpoint.",
        ),
        "sandbox list",
    )
    items = _items(payload)
    redacted = [_redact_template(item) for item in items]
    visible = redacted if getattr(args, "all", False) else [
        item for item in redacted if _approved(item)
    ]

    if config.json_output:
        _emit(
            config,
            {
                "action": "list",
                # The same approved-only selection the human view shows: a
                # proposed or rejected template is not something the caller can
                # launch, so it must not look available to a script either.
                "items": visible,
                "total_count": _as_int(payload.get("total_count"), len(redacted)),
                "offset": _as_int(payload.get("offset"), 0),
                "limit": _as_int(payload.get("limit"), len(redacted)),
                "has_more": bool(payload.get("has_more")),
                "shown": len(visible),
                "approved_only": not getattr(args, "all", False),
                "sandboxes_enabled": payload.get("sandboxes_enabled"),
                "custom_tooling_enabled": payload.get("custom_tooling_enabled"),
            },
        )
        return 0

    _print_list(out, visible, payload, approved_only=not getattr(args, "all", False))
    return 0


def _print_list(
    out: TextIO,
    templates: list[dict[str, Any]],
    payload: Mapping[str, Any],
    *,
    approved_only: bool,
) -> None:
    if templates:
        header = (
            f"{'NAME':<{NAME_WIDTH}}  {'ID':<8}  {'STATUS':<8}  "
            f"{'IMAGE':<{IMAGE_WIDTH}}  {'NETWORK':<{NETWORK_WIDTH}}  "
            f"{'MEM':>5}  {'CPU':>4}  {'DISK':>5}  {'TIMEOUT':>7}"
        )
        out.write(header + "\n")
        for item in templates:
            name = _clip(item.get("name"), NAME_WIDTH)
            image = _clip(item.get("image"), IMAGE_WIDTH)
            network = _clip(item.get("network_mode"), NETWORK_WIDTH)
            timeout = _as_int(item.get("timeout_seconds"))
            out.write(
                f"{name:<{NAME_WIDTH}}  {_short(item.get('id')):<8}  "
                f"{_clip(item.get('status'), 8):<8}  "
                f"{image:<{IMAGE_WIDTH}}  {network:<{NETWORK_WIDTH}}  "
                f"{_number(item.get('memory_limit')):>5}  "
                f"{_number(item.get('cpu_limit')):>4}  "
                f"{_number(item.get('disk_limit')):>5}  "
                f"{timeout:>6}s\n"
            )
    else:
        out.write("No sandbox templates matched.\n")

    total = _as_int(payload.get("total_count"), len(templates))
    scope = "approved templates" if approved_only else "templates"
    out.write(f"\n{len(templates)} of {total} {scope} shown.")
    if approved_only:
        out.write(" Use --all to include proposed and rejected templates.")
    out.write("\n")
    if payload.get("has_more"):
        out.write(
            "More templates exist than the server returned on this page; "
            "the list endpoint pages at its own limit.\n"
        )
    if payload.get("sandboxes_enabled") is False:
        out.write("Sandboxes are disabled for this organization.\n")


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def _run_get(
    args: argparse.Namespace, config: CliConfig, api: ApiClient, out: TextIO
) -> int:
    identifier = str(getattr(args, "template", "") or "").strip()
    if not identifier:
        raise CliError("A template name or id is required.", exit_code=2, code="usage")

    template = _resolve_template(api, identifier)

    if config.json_output:
        _emit(config, {"action": "get", "template": _redact_template(template)})
        return 0

    _print_detail(out, _redact_template(template))
    return 0


def _resolve_template(api: ApiClient, identifier: str) -> dict[str, Any]:
    """Fetch one template by UUID directly, or by name via the list endpoint."""
    if _is_uuid(identifier):
        return _payload_dict(
            _api_get(
                api,
                f"{TEMPLATES_PATH}/{identifier}",
                not_found=f"No sandbox template with id {identifier} is available.",
            ),
            "sandbox get",
        )

    payload = _payload_dict(
        _api_get(api, TEMPLATES_PATH), "sandbox get"
    )
    items = _items(payload)
    exact = [item for item in items if str(item.get("name")) == identifier]
    matches = exact or [
        item
        for item in items
        if str(item.get("name", "")).casefold() == identifier.casefold()
    ]
    if not matches:
        available = ", ".join(str(item.get("name")) for item in items if item.get("name"))
        hint = f" Available: {available}." if available else ""
        raise CliError(
            f"No sandbox template named {identifier!r} is available to this key.{hint}",
            exit_code=1,
            code="not_found",
        )
    template_id = matches[0].get("id")
    if not template_id:
        raise CliError(
            f"The server returned a template named {identifier!r} without an id.",
            code="bad_response",
        )
    return _payload_dict(
        _api_get(
            api,
            f"{TEMPLATES_PATH}/{template_id}",
            not_found=f"No sandbox template named {identifier!r} is available.",
        ),
        "sandbox get",
    )


def _print_detail(out: TextIO, template: Mapping[str, Any]) -> None:
    out.write(f"id:            {_text(template.get('id'))}\n")
    out.write(f"name:          {_text(template.get('name'))}\n")
    out.write(f"status:        {_text(template.get('status'))}\n")
    description = _text(template.get("description"), "")
    if description:
        out.write(f"description:   {description}\n")
    out.write(f"scope:         {_text(template.get('scope'))}\n")
    out.write(f"image:         {_text(template.get('image'))}\n")

    repo_url = _text(template.get("repo_url"), "")
    branch = _text(template.get("branch"), "")
    if repo_url or branch:
        out.write(
            f"repo:          {repo_url or '(none)'}"
            + (f" @ {branch}" if branch else "")
            + "\n"
        )
    out.write(f"working dir:   {_text(template.get('working_dir'))}\n")
    out.write(f"network:       {_text(template.get('network_mode'))}\n")

    hosts = template.get("allowed_hosts") or []
    if isinstance(hosts, list) and hosts:
        out.write("allowed hosts: " + ", ".join(str(host) for host in hosts) + "\n")
    else:
        out.write("allowed hosts: (none)\n")

    out.write(
        "limits:        memory "
        f"{_number(template.get('memory_limit'))}, cpu "
        f"{_number(template.get('cpu_limit'))}, disk "
        f"{_number(template.get('disk_limit'))}\n"
    )
    out.write(f"timeout:       {_as_int(template.get('timeout_seconds'))}s\n")

    commands = template.get("setup_commands") or []
    if isinstance(commands, list) and commands:
        out.write(f"setup commands ({len(commands)}):\n")
        for index, command in enumerate(commands, start=1):
            out.write(f"  {index}. {command}\n")
    else:
        out.write("setup commands: (none)\n")

    env_vars = template.get("env_vars") or {}
    if isinstance(env_vars, Mapping) and env_vars:
        out.write("env vars (values are never shown):\n")
        for name, marker in env_vars.items():
            out.write(f"  {name}: {marker}\n")
    else:
        out.write("env vars:      (none)\n")

    out.write(f"created:       {_stamp(template.get('created_at'))}\n")
    out.write(f"updated:       {_stamp(template.get('updated_at'))}\n")
    out.write(f"created by:    {_text(template.get('created_by'))}\n")
    owner = template.get("owner_user_id") or template.get("owner_group_id")
    out.write(f"owner:         {_text(owner)}\n")
