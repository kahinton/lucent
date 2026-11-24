"""Server-side policy for a script task's declared Lucent tool access.

A script task that declares ``execution_config.tool_access`` receives a
short-lived API key scoped to ``script-tool-access`` (see
``daemon.dispatch.script_executor``). ``/mcp`` is the only surface that key
works on, and ``tool_policy`` discovery there is ``"*"`` — so without a check
here the key could call every tool the daemon-service owner can, not just the
names the declaration lists.

This middleware is that check. It sits inside the MCP server, after
``MCPAuthMiddleware`` has verified the key, so the classification comes from
the verified row's ``scopes`` and the declaration is looked up by the task id
encoded in the key's name. Nothing a caller sends in a header or in the
request body can move the caller into — or out of — the script branch.

Rules, in order:

1. Only a key carrying ``script-tool-access`` is affected. Every other caller
   passes through untouched, as does every non-``tools/call`` request.
2. A hard-deny set is refused unconditionally, even when the declaration names
   the tool. Each entry is an indirect route back to a capability a script
   cannot be granted directly: spawning work, minting grants, running managed
   tools or sandbox commands, or creating/approving definitions and consent.
3. Everything else is default-deny against the task's declaration. A tool the
   task did not declare — or a declaration that cannot be resolved — is
   refused.

Blocked and failed calls are written to ``tool_call_audit_log`` on a
best-effort basis. An audit failure is logged and never fails the tool call.
"""

from __future__ import annotations

import json
import time
from typing import Any
from uuid import UUID

from mcp.server.context import CallNext, HandlerResult, ServerMiddleware, ServerRequestContext
from mcp.types import CallToolResult, TextContent

from lucent.auth import get_current_api_key_info
from lucent.db.tool_audit import classify_tool_result
from lucent.llm.tool_approval import canonical_tool_name
from lucent.logging import get_logger

logger = get_logger("llm.script_tool_access")

#: The scope minted for a script task's declared tool access.
SCRIPT_TOOL_ACCESS_SCOPE = "script-tool-access"

#: Tools a script may never call, even when its declaration names them. Each
#: one routes around the declaration back to a capability the script was not
#: granted: spawning requests/tasks/schedules/workflows/daemon work, granting
#: access, executing sandbox commands or managed tools, or creating definitions
#: and deciding capability consent (the human-in-the-loop gate itself).
SCRIPT_TOOL_HARD_DENY_TOOLS = frozenset({
    "create_request",
    "create_task",
    "create_schedule",
    "create_workflow",
    "create_daemon_task",
    "exec_sandbox_command",
    "run_managed_tool",
    "create_agent_definition",
    "create_skill_definition",
    "create_hook_definition",
    "create_tool_definition",
    "create_mcp_server_definition",
    "decide_capability_consent",
})

#: Prefixes denied for the same reason as :data:`SCRIPT_TOOL_HARD_DENY_TOOLS`.
SCRIPT_TOOL_HARD_DENY_PREFIXES = ("grant_",)

#: Key names are minted as ``script-tool-<task_id>-<hex>`` so the task id can
#: be recovered server-side rather than trusted from a header.
_KEY_NAME_PREFIX = "script-tool-"


def _task_id_from_key_name(name: str | None) -> str | None:
    """Recover the declaring task id from a script tool key's name."""
    key_name = str(name or "")
    if not key_name.startswith(_KEY_NAME_PREFIX):
        return None
    candidate = key_name[len(_KEY_NAME_PREFIX):][:36]
    try:
        return str(UUID(candidate))
    except (TypeError, ValueError):
        return None


def _is_hard_denied(tool_name: str) -> bool:
    return tool_name in SCRIPT_TOOL_HARD_DENY_TOOLS or any(
        tool_name.startswith(prefix) for prefix in SCRIPT_TOOL_HARD_DENY_PREFIXES
    )


def _declared_tool_names(task: dict[str, Any] | None) -> set[str] | None:
    """The canonical tool names a task declared, or None when it declared none.

    ``execution_config`` is written as a JSON *string* into a ``jsonb`` column,
    so a task row reads back with the config as a ``str`` rather than a dict.
    Unwrap it before parsing, exactly as the dispatcher does; a string that is
    malformed or decodes to a non-object resolves to None. Malformed
    declarations resolve to None, which default-denies: a broken declaration
    must never widen access.
    """
    config = (task or {}).get("execution_config")
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (TypeError, ValueError):
            return None
    if not isinstance(config, dict):
        return None
    declaration = config.get("tool_access")
    if not isinstance(declaration, dict):
        return None
    tools = declaration.get("tools")
    if not isinstance(tools, list):
        return None
    names = {
        canonical_tool_name(item) for item in tools if isinstance(item, str)
    }
    names.discard("")
    return names or None


def _is_script_caller(key_info: dict[str, Any] | None) -> bool:
    if not key_info:
        return False
    return SCRIPT_TOOL_ACCESS_SCOPE in (key_info.get("scopes") or ())


def _result_text(result: Any) -> str:
    """Best-effort text of a tool result, for audit classification."""
    if result is None:
        return ""
    content = getattr(result, "content", None)
    if isinstance(content, list):
        parts = [
            item.text for item in content if isinstance(getattr(item, "text", None), str)
        ]
        return "\n".join(parts)
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, default=str)
    except Exception:  # noqa: BLE001 — audit text is never worth failing over
        return str(result)


def _result_is_error(result: Any) -> bool:
    flag = getattr(result, "isError", None)
    if flag is None:
        flag = getattr(result, "is_error", None)
    return bool(flag)


async def _load_task(task_id: str, organization_id: Any) -> dict[str, Any] | None:
    """Load the declaring task, or None when it cannot be resolved."""
    if not organization_id:
        return None
    from lucent.db import get_pool
    from lucent.db.requests import RequestRepository

    repo = RequestRepository(await get_pool())
    return await repo.get_task(task_id, str(organization_id))


async def _audit_call(
    *,
    key_info: dict[str, Any],
    tool_name: str,
    status: str,
    failure_class: str | None,
    error_message: str | None,
    arguments: Any,
    task_id: str | None,
    task: dict[str, Any] | None,
    duration_ms: int | None = None,
    output: str | None = None,
) -> None:
    """Write one audit row for a script tool call; never raises.

    ``api_key_id`` is passed through the context because it is the column this
    path exists to populate — every script call is attributable to the key that
    was minted for it.
    """
    try:
        from lucent.db import get_pool
        from lucent.db.tool_audit import ToolAuditRepository

        # The key is owned by the daemon-service account; the declaration is
        # the work of the requesting user the key's memory scope names.
        user_id = key_info.get("memory_scope_user_id") or key_info.get("user_id")
        await ToolAuditRepository(await get_pool()).log_tool_call(
            tool_name=tool_name or "unknown",
            status=status,
            source="mcp.script_tool_access",
            duration_ms=duration_ms,
            input_payload=arguments if isinstance(arguments, dict) else {},
            output_payload=output,
            failure_class=failure_class,
            error_message=error_message,
            context={
                "task_id": task_id,
                "request_id": (task or {}).get("request_id"),
                "api_key_id": key_info.get("id"),
                "organization_id": key_info.get("organization_id"),
                "user_id": user_id,
            },
            metadata={"script_task_id": task_id},
        )
    except Exception:  # noqa: BLE001 — an audit failure must not fail the call
        logger.warning(
            "Script tool access audit write failed for tool %s", tool_name, exc_info=True
        )


class ScriptToolAccessMiddleware(ServerMiddleware[Any]):
    """Confine a ``script-tool-access`` key to its task's declared tools.

    Reads the verified key's scopes from request context, never from the MCP
    message. Registered outermost on the server so a denied call never reaches
    the approval gate or the handler.
    """

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)

        key_info = get_current_api_key_info()
        if not _is_script_caller(key_info):
            # Every other caller — user keys, remote sessions, web sessions —
            # is exactly as it was before this middleware existed.
            return await call_next(ctx)

        params = ctx.params or {}
        raw_name = params.get("name")
        tool_name = canonical_tool_name(raw_name) or "unknown"
        arguments = params.get("arguments")
        task_id = _task_id_from_key_name(key_info.get("name"))

        task: dict[str, Any] | None = None
        load_error: Exception | None = None
        if task_id:
            try:
                task = await _load_task(task_id, key_info.get("organization_id"))
            except Exception as exc:  # noqa: BLE001 — fail closed, not open
                load_error = exc

        # The hard-deny set is checked before the declaration is consulted: no
        # declaration, however written, can name its way past it.
        hard_denied = _is_hard_denied(tool_name)
        declared = None if hard_denied else _declared_tool_names(task)

        if hard_denied:
            refusal = self._refusal(
                text=(
                    f"Tool is not allowed: '{tool_name}' is unconditionally denied "
                    f"by the tool_access policy (script task {task_id or 'unknown'}), "
                    "even when a declaration names it."
                ),
            )
        elif load_error is not None or task is None:
            logger.warning(
                "Script tool access: task %s could not be loaded (%s); denying %s",
                task_id or "-",
                type(load_error).__name__ if load_error else "not found",
                tool_name,
            )
            refusal = self._refusal(
                text=(
                    f"Tool is not allowed: '{tool_name}' — the tool_access declaration "
                    f"for script task {task_id or 'unknown'} could not be verified, so "
                    "the call is denied by default."
                ),
            )
        elif declared is None:
            refusal = self._refusal(
                text=(
                    f"Tool is not allowed: '{tool_name}' — script task {task_id} has no "
                    "tool_access declaration; script tool calls are deny-by-default."
                ),
            )
        elif tool_name not in declared:
            refusal = self._refusal(
                text=(
                    f"Tool is not allowed: '{tool_name}' is not declared in the "
                    f"tool_access declaration for script task {task_id}. Declared "
                    f"tools: {sorted(declared)}."
                ),
            )
        else:
            refusal = None

        if refusal is not None:
            message = refusal.content[0].text
            status, failure_class, error_message = classify_tool_result(
                message, is_error=True
            )
            await _audit_call(
                key_info=key_info,
                tool_name=tool_name,
                status=status,
                failure_class=failure_class,
                error_message=error_message,
                arguments=arguments,
                task_id=task_id,
                task=task,
                output=message,
            )
            return refusal

        started = time.monotonic()
        try:
            result = await call_next(ctx)
        except Exception as exc:  # noqa: BLE001 — audit, then let it propagate
            await _audit_call(
                key_info=key_info,
                tool_name=tool_name,
                status="failed",
                failure_class=type(exc).__name__,
                error_message=str(exc),
                arguments=arguments,
                task_id=task_id,
                task=task,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise

        output = _result_text(result)
        status, failure_class, error_message = classify_tool_result(
            output, is_error=_result_is_error(result)
        )
        await _audit_call(
            key_info=key_info,
            tool_name=tool_name,
            status=status,
            failure_class=failure_class,
            error_message=error_message,
            arguments=arguments,
            task_id=task_id,
            task=task,
            duration_ms=int((time.monotonic() - started) * 1000),
            output=output,
        )
        return result

    @staticmethod
    def _refusal(*, text: str) -> CallToolResult:
        """Render a refusal the model can read and the audit can classify.

        The leading "Tool is not allowed" is what ``classify_tool_result``
        matches for a ``blocked`` status; the text also names the refused tool
        and the declaration (the script task) it was checked against.
        """
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            is_error=True,
        )


__all__ = [
    "SCRIPT_TOOL_ACCESS_SCOPE",
    "SCRIPT_TOOL_HARD_DENY_PREFIXES",
    "SCRIPT_TOOL_HARD_DENY_TOOLS",
    "ScriptToolAccessMiddleware",
]
