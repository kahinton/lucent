"""MCP tools for tool-call audit analysis and improvement proposals."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from mcp.server import MCPServer as FastMCP

from lucent.db import DefinitionRepository, ToolAuditRepository, get_pool
from lucent.tools.memories import _get_current_user_context


def _serialize(obj: Any) -> str:
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    return str(obj)


# The MCP transport frames a tool result as a single SSE message. A payload
# larger than this many bytes cannot be delivered: the client aborts and the
# caller receives an unparseable error instead of JSON. ``analyze_tool_failure_
# patterns`` can legally be called with ``limit=100``, and each pattern carries
# 3 sample rows plus a nested ``proposal_evidence`` that duplicates the same
# arrays, so its serialized form can exceed this limit. The response must be
# bounded server-side so the worst legal argument still returns parseable JSON.
SSE_FRAME_LIMIT_BYTES = 1_048_576
# Target comfortably under the hard frame limit, leaving room for JSON-RPC/SSE
# framing overhead.
_RESPONSE_BUDGET_BYTES = 900_000


def _serialized_size(payload: Any) -> int:
    """UTF-8 byte length of the exact serialization the tool returns."""
    return len(json.dumps(payload, default=_serialize).encode("utf-8"))


def _bound_analysis_payload(
    result: dict[str, Any],
    *,
    max_bytes: int = _RESPONSE_BUDGET_BYTES,
) -> dict[str, Any]:
    """Bound ``analyze_tool_failure_patterns`` output to one transportable frame.

    ``result["patterns"]`` arrives sorted by ``failure_count`` descending, so the
    order is deterministic and an omitted pattern is predictable: the
    lowest-value (trailing) patterns are the ones dropped. Reductions are never
    silent — ``truncated`` is always present and ``patterns_omitted`` counts the
    whole patterns dropped. Per-pattern detail is shed first (the duplicated
    ``proposal_evidence``, then ``sample_failures``) so pattern coverage is kept
    as long as possible.
    """
    result["truncated"] = False
    result["patterns_omitted"] = 0
    if _serialized_size(result) <= max_bytes:
        return result

    patterns = result.get("patterns") or []
    total = len(patterns)
    result["truncated"] = True
    result["detail_truncated"] = True

    # Stage 1 — shed per-pattern detail while keeping every pattern.
    for keep_samples in (1, 0):
        for pattern in patterns:
            pattern.pop("proposal_evidence", None)
            if keep_samples == 0:
                pattern.pop("sample_failures", None)
            else:
                samples = pattern.get("sample_failures") or []
                pattern["sample_failures"] = samples[:keep_samples]
        if _serialized_size(result) <= max_bytes:
            return result

    # Stage 2 — still too large; drop trailing patterns (deterministic order).
    while patterns and _serialized_size(result) > max_bytes:
        patterns.pop()
        result["patterns_omitted"] = total - len(patterns)
    return result


def _parse_json_object(value: dict | str | None) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = json.loads(value or "{}")
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("proposal_evidence/config must be a JSON object")


def _owner_args_for_context(
    user_id: UUID,
    user_role: str | None,
    memory_scope: str | None,
) -> dict:
    # Scoped contexts pin the acting user; unscoped daemon contexts fall
    # through to the repository default (org owner attached).
    if user_role != "daemon" or memory_scope == "user":
        return {"owner_user_id": str(user_id)}
    return {}


def _proposal_outcome_note(
    outcome: str,
    *,
    existing_id: str | None = None,
    suppressed_by: dict | None = None,
) -> str:
    if outcome == "existing":
        return (
            f"Equivalent proposal {existing_id} is already pending review. Nothing "
            "was created or changed; do not retry — it is awaiting a human decision."
        )
    if outcome == "updated":
        return (
            f"Merged the new evidence into pending proposal {existing_id}. It "
            "remains pending; do not file another proposal for this subject."
        )
    if outcome == "suppressed":
        prior = suppressed_by or {}
        reason = prior.get("reason") or "no reason recorded"
        return (
            f"Suppressed: an equivalent proposal {prior.get('id')} was rejected "
            f"earlier ({reason}). Do not retry unless you have materially new "
            "evidence — a different mechanism, or a reproduced failure the "
            "rejection did not consider."
        )
    return (
        "Submitted for human review. Approval is required before this "
        "definition changes agent behavior. If this is a skill proposal, "
        "grant it to the recommended agent after approval."
    )


def register_tool_audit_tools(mcp: FastMCP) -> None:
    """Register tool audit analysis tools with the MCP server."""

    @mcp.tool(
        description="""Analyze repeated tool-call failures from tool_call_audit_log.

Use during learning extraction or definition improvement planning. This reads
operational audit rows, not memories, and returns aggregated failure patterns
with evidence suitable for proposing agent/skill/hook updates.

Args:
    since_days: Lookback window in days (default 7, max 90)
    min_failures: Minimum repeated failures before reporting a pattern (default 3)
    limit: Max patterns to return (default 20)

Returns: JSON containing repeated failure patterns, evidence, and recommended actions."""
    )
    async def analyze_tool_failure_patterns(
        since_days: int = 7,
        min_failures: int = 3,
        limit: int = 20,
    ) -> str:
        _user_id, org_id, _role, _memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        pool = await get_pool()
        repo = ToolAuditRepository(pool)
        result = await repo.analyze_failure_patterns(
            org_id=str(org_id),
            since_days=since_days,
            min_failures=min_failures,
            limit=limit,
        )
        result["note"] = (
            "Use propose_definition_improvement for patterns with enough evidence. "
            "Do not create memories for raw audit rows; only definition proposals "
            "or later distilled learning memories should be created."
        )
        return json.dumps(
            _bound_analysis_payload(result), default=_serialize
        )

    @mcp.tool(
        description="""Propose an agent/skill/hook definition improvement for human approval.

Use after analyze_tool_failure_patterns finds a repeated failure pattern. The
proposal starts in status='proposed' and must be approved before it changes
runtime behavior. Always include proposal_reason and proposal_evidence so the
reviewer can see why the change is suggested.

Check list_proposals for the same subject first. Proposing an idea that is
already pending, or that was already rejected without new evidence, is a
failure — not diligence.

Recommended use:
- Repeated failures by one agent/tool -> propose a focused skill and include
  recommended_agent_id/recommended_agent_type in evidence.
- Repeated failures tied to an existing skill -> propose an improved skill.
- Cross-agent failures for one tool -> propose a generic skill or hook.

Args:
    definition_type: 'skill', 'agent', or 'hook'
    name: Proposed definition name
    description: Short description shown in proposal lists
    content: Full definition content (SKILL.md, AGENT.md, or hook content)
    proposal_reason: Human-readable reason for the suggestion
    proposal_evidence: JSON object from analyze_tool_failure_patterns or similar evidence
    recommended_agent_id: Optional agent ID this proposed skill should later be granted to.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    recommended_agent_type: Optional agent type/name this proposal targets
    trigger_event: Hook trigger event when definition_type='hook'
    action_type: Hook action type when definition_type='hook'
    config: Hook config JSON object when definition_type='hook'

Returns: JSON with a machine-readable ``outcome`` and, where applicable, the
    matched proposal ID. Read ``outcome`` before doing anything else:
    - ``created`` — new proposal awaiting human review; stop.
    - ``existing`` — an equivalent proposal is already pending; nothing changed; do not retry.
    - ``updated`` — your evidence merged into the pending proposal; do not file another.
    - ``suppressed`` — an equivalent proposal was rejected earlier; the response carries
      the reason. Resubmit only with materially new evidence the rejection did not consider.
    Rejected proposals are preserved with their reasons and are not listed as pending."""
    )
    async def propose_definition_improvement(
        definition_type: str,
        name: str,
        description: str,
        content: str,
        proposal_reason: str,
        proposal_evidence: dict | str | None = None,
        recommended_agent_id: str = "",
        recommended_agent_type: str = "",
        trigger_event: str = "before_tool_call",
        action_type: str = "static_context",
        config: dict | str | None = None,
    ) -> str:
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        if not user_id:
            return json.dumps({"error": "No user context"})
        if definition_type not in {"agent", "skill", "hook"}:
            return json.dumps({"error": "definition_type must be 'agent', 'skill', or 'hook'"})
        if not name or len(name) > 64:
            return json.dumps({"error": "name is required and must be <= 64 characters"})
        if not content:
            return json.dumps({"error": "content is required"})
        if not proposal_reason:
            return json.dumps({"error": "proposal_reason is required"})
        try:
            evidence = _parse_json_object(proposal_evidence)
            hook_config = _parse_json_object(config)
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if recommended_agent_id:
            evidence.setdefault("recommended_agent_id", recommended_agent_id)
        if recommended_agent_type:
            evidence.setdefault("recommended_agent_type", recommended_agent_type)
        evidence.setdefault("proposal_source", "tool_failure_learning")

        repo = DefinitionRepository(await get_pool())
        owner_args = _owner_args_for_context(user_id, user_role, memory_scope)
        try:
            if definition_type == "agent":
                result = await repo.create_agent(
                    name=name,
                    description=description,
                    content=content,
                    org_id=str(org_id),
                    created_by=str(user_id),
                    proposal_reason=proposal_reason,
                    proposal_evidence=evidence,
                    **owner_args,
                )
            elif definition_type == "skill":
                result = await repo.create_skill(
                    name=name,
                    description=description,
                    content=content,
                    org_id=str(org_id),
                    created_by=str(user_id),
                    proposal_reason=proposal_reason,
                    proposal_evidence=evidence,
                    **owner_args,
                )
            else:
                result = await repo.create_hook(
                    name=name,
                    description=description,
                    trigger_event=trigger_event,
                    action_type=action_type,
                    content=content,
                    config=hook_config,
                    org_id=str(org_id),
                    created_by=str(user_id),
                    proposal_reason=proposal_reason,
                    proposal_evidence=evidence,
                    **owner_args,
                )
        except Exception as exc:
            return json.dumps({"error": f"Failed to create proposal: {exc}"})

        outcome = result.get("proposal_outcome", "created")
        existing_id = (
            str(result["id"]) if result.get("id") else result.get("dedup", {}).get("matched_id")
        )
        suppressed_by = result.get("suppressed_by")
        effective_evidence = result.get("proposal_evidence") or evidence
        payload = {
            "id": str(result["id"]) if result.get("id") else None,
            "name": result.get("name") or name,
            "definition_type": definition_type,
            "status": result.get("status"),
            "outcome": outcome,
            "proposal_reason": result.get("proposal_reason", proposal_reason),
            "proposal_evidence": effective_evidence,
            "note": _proposal_outcome_note(
                outcome, existing_id=existing_id, suppressed_by=suppressed_by,
            ),
        }
        if "dedup" in result:
            payload["dedup"] = result["dedup"]
        if suppressed_by:
            payload["suppressed_by"] = suppressed_by
        if isinstance(effective_evidence, dict) and effective_evidence.get("prior_rejection"):
            payload["prior_rejection"] = effective_evidence["prior_rejection"]
        return json.dumps(payload, default=_serialize)
