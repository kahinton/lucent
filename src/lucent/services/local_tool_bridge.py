"""Run a tool on the user's own machine, through their connected chat client.

A chat turn executes on the server (``lucent.services.chat_turns``): the tool
loop, and every tool it can reach, lives in the ``lucent-server`` process. That
is the right home for memory, requests, and sandboxes, and the wrong home for
"list the folder on my laptop." This module is the missing direction of travel.

The server registers a small, fixed set of **client-executed** tools
(:data:`LOCAL_CLIENT_TOOLS`). When the model calls one, the handler here does
not touch a filesystem: it emits a ``tool_execution_request`` onto the turn's
event stream (the same per-session channel ``request_approval`` uses) and
awaits the answer on the shared :data:`~lucent.llm.tool_approval.interaction_broker`.
The user's client — the ``lucent-cli`` chat client, which is already reading
that stream — performs the operation locally and posts the result to
``POST /api/chat/interactions/{request_id}/tool-result``. The text comes back
to the model labelled as having come from the user's machine.

Why the broker is reused rather than replaced: there is exactly one live
channel per chat session, one pending map, and one one-shot resolution path,
all in-process (Lucent runs a single uvicorn worker). A second future registry
would double the ways a turn can dead-end. See ``lucent.llm.tool_approval`` for
the single-worker assumption.

**Security boundary — read this before adding checks.** The server records the
model's arguments verbatim and relays the client's result verbatim. It performs
**no path validation**, and must not pretend to: the filesystem being read is
not reachable from this process, so a server-side "allowed roots" check would
be theatre — it would validate against the *container's* paths while the client
reads the user's. Confinement belongs where the bytes are, in the client
(sibling work owns it): resolve against a granted root, reject escapes with
``os.path.commonpath``, resolve symlinks. The server's only duties are
authentication, delivery, one-shot consumption, and a hard size cap on the
result. Do not add a path check here; it would create a false sense of safety
without constraining anything.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server import MCPServer as FastMCP

from lucent.llm.context import get_llm_context
from lucent.llm.tool_approval import canonical_tool_name, interaction_broker
from lucent.logging import get_logger
from lucent.tools.annotations import READ_ONLY

logger = get_logger("services.local_tool_bridge")

#: Tools this server never executes itself; it relays them to the client.
LOCAL_CLIENT_TOOLS: frozenset[str] = frozenset({"local_list_directory"})

#: How long a client-executed tool waits before the model is told no one
#: answered. Bounded well under the turn's idle timeout for the same reason an
#: approval prompt is: an unreachable client must surface as a clean tool
#: result, not a dead turn.
LOCAL_TOOL_TIMEOUT_SECONDS = 120

#: Hard cap on one client result. Enforced at the route (413) so an oversized
#: listing cannot be used to bloat the turn's event stream or the model
#: context; 64 KiB is generous for a directory listing and small enough to
#: stay inside every provider's context.
MAX_TOOL_RESULT_BYTES = 64 * 1024

_NO_RESPONSE_TEMPLATE = (
    "No response from the client: `{tool}` did not run on the user's machine. "
    "Their local client is not connected, or did not answer within {seconds:g} "
    "seconds. Do not retry in a loop; tell the user their local client must be "
    "connected for local tools to work."
)


def is_local_client_tool(tool_name: str | None) -> bool:
    """Whether *tool_name* is executed by the client rather than by the server."""
    return canonical_tool_name(tool_name) in LOCAL_CLIENT_TOOLS


async def request_local_tool_result(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Relay *tool_name* to the connected client and wait for its result.

    Returns ``{"result": "..."}`` when the client answered, or ``None`` when
    there was no channel (no client attached to this session) or the wait
    expired. The caller turns ``None`` into a tool result the model can read;
    raising here would abort the turn instead of letting the model adapt.
    """
    if not is_local_client_tool(tool_name):
        raise ValueError(f"{tool_name!r} is not a client-executed tool")
    context = get_llm_context()
    return await interaction_broker.request_tool_result(
        session_id=context.get("session_id"),
        turn_id=context.get("turn_id"),
        tool_name=tool_name,
        tool_input=dict(arguments or {}),
        timeout_seconds=(
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(LOCAL_TOOL_TIMEOUT_SECONDS)
        ),
    )


async def _run_local_tool(tool_name: str, arguments: dict[str, Any]) -> str:
    """Execute one client tool end to end and format the model-facing result."""
    answer = await request_local_tool_result(tool_name, arguments)
    if answer is None:
        return _NO_RESPONSE_TEMPLATE.format(
            tool=tool_name, seconds=float(LOCAL_TOOL_TIMEOUT_SECONDS)
        )
    output = str(answer.get("result") or "")
    if not output.strip():
        output = "(the client returned an empty result)"
    # Label the provenance: the model must know this text describes the user's
    # machine, not Lucent's container, or it will reason about the wrong paths.
    return (
        f"Result of `{tool_name}` executed on the user's local machine "
        f"(arguments: {json.dumps(arguments, sort_keys=True)}):\n{output}"
    )


async def local_list_directory(path: str = ".") -> str:
    """List a directory on the user's own machine.

    The listing is performed by the user's connected local client, not by the
    Lucent server. If no client is attached (or it does not answer), the tool
    returns a plain "no response from the client" message rather than hanging
    the turn — the model should relay that to the user instead of retrying.
    """
    return await _run_local_tool("local_list_directory", {"path": path})


_LOCAL_LIST_DIRECTORY_DESCRIPTION = """List a directory on the user's own local machine.

This tool does not read a filesystem on the Lucent server. The request is
delivered to the user's connected local chat client, which performs the listing
on the machine it is running on and returns the output. Use it when the user
refers to files or folders on their computer that server-side file tools cannot
see.

If no local client is connected, or it does not answer in time, the tool
returns a clear "no response from the client" message. Do not retry in a loop:
tell the user their local client must be connected.

`path` is interpreted on the client's machine — pass exactly what the user
described. The server does not validate paths against the user's filesystem;
the client enforces its own allowed roots.

Args:
    path: Directory path on the user's machine. Defaults to the client's
        current working directory.

Returns: The client's directory listing (or its error message), labelled with
the machine it came from."""


def register_local_client_tools(mcp: FastMCP) -> None:
    """Register the tools the user's client executes on its own machine."""
    mcp.tool(
        annotations=READ_ONLY,
        description=_LOCAL_LIST_DIRECTORY_DESCRIPTION,
    )(local_list_directory)


__all__ = [
    "LOCAL_CLIENT_TOOLS",
    "LOCAL_TOOL_TIMEOUT_SECONDS",
    "MAX_TOOL_RESULT_BYTES",
    "is_local_client_tool",
    "local_list_directory",
    "register_local_client_tools",
    "request_local_tool_result",
]
