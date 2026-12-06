"""Every tool the request-review gate names must be reachable by the reviewer.

The gate is the review prompt (built in ``daemon/review/lifecycle.py``) plus
the ``request-review`` agent definition. Both tell the reviewer to call
specific Lucent tools, and the daemon's memory-attestation check treats the
``update_memory`` calls as a hard precondition. A review told to call a tool
its session cannot reach returns a verdict it could not support; the daemon
then sends the request back for rework the task agent cannot perform, burning
the request's rework budget on a composition defect.

This is the real invariant, pinned at the grant-composition level: every gate
tool is registered on Lucent's MCP server, resolved into the review task's
carrier, and cannot be added to the agent definition without a matching entry
in the daemon's gate-tool set.
"""

from __future__ import annotations

import re
from pathlib import Path

from daemon.review import lifecycle


def _agent_definition_path() -> Path:
    repo_root = Path(lifecycle.__file__).resolve().parents[2]
    return (
        repo_root
        / ".github"
        / "agents"
        / "definitions"
        / "request-review"
        / "AGENT.md"
    )


def _registered_tool_names() -> frozenset[str]:
    """The authoritative MCP registry: a name absent here cannot be called."""
    from lucent.server import mcp

    return frozenset(mcp._tool_manager._tools)


def _gate_tools_named_in_agent_definition() -> set[str]:
    text = _agent_definition_path().read_text(encoding="utf-8")
    registered = _registered_tool_names()
    gate = set(lifecycle._REVIEW_GATE_TOOLS)
    # Backticked snake_case identifiers are how the definition names a call.
    # Keep only ones that are either registered tools or declared gate tools,
    # so prose identifiers (``progress_notes``, ``task_id``) are not mistaken
    # for capabilities.
    return set(re.findall(r"`([a-z][a-z0-9_]*)", text)) & (registered | gate)


def test_agent_definition_names_no_tool_outside_the_declared_gate_set():
    unknown = _gate_tools_named_in_agent_definition() - set(
        lifecycle._REVIEW_GATE_TOOLS
    )
    assert not unknown, (
        "the request-review agent definition names tools missing from "
        f"lifecycle._REVIEW_GATE_TOOLS: {sorted(unknown)}"
    )


def test_every_gate_tool_is_registered_on_the_mcp_server():
    missing = set(lifecycle._REVIEW_GATE_TOOLS) - _registered_tool_names()
    assert not missing, f"gate names tools the MCP server does not expose: {sorted(missing)}"


def test_every_gate_tool_is_resolved_into_the_review_task_carrier():
    from lucent.tool_policy import memory_server_tools_for_task

    carrier = memory_server_tools_for_task("request-review")
    assert carrier, "the review task's memory-server carrier must not be empty"
    if "*" in carrier:
        return
    missing = set(lifecycle._REVIEW_GATE_TOOLS) - set(carrier)
    assert not missing, f"the review carrier does not grant gate tools: {sorted(missing)}"


def test_review_memory_step_tools_are_part_of_the_gate_set():
    missing = set(lifecycle._REVIEW_REQUIRED_MEMORY_TOOLS) - set(
        lifecycle._REVIEW_GATE_TOOLS
    )
    assert not missing, (
        "the mandatory memory step requires tools absent from the gate set: "
        f"{sorted(missing)}"
    )
