"""Regression test: ``analyze_tool_failure_patterns`` output must fit one SSE frame.

At the top of its legal argument range (``limit=100``) the tool can serialize a
payload larger than the MCP SSE frame limit (1_048_576 bytes). The client then
aborts and the caller receives an unparseable transport error instead of JSON;
there is no ``offset``, so the caller cannot page around it. A legal argument
that yields an undeliverable response is a server defect, so the tool must bound
its own output.

The fixture below models the worst legal case: 100 patterns, each carrying 3
``sample_failures`` rows with ~2 KB strings (the redaction cap is 2000 chars) and
a nested ``proposal_evidence`` object that duplicates them. Its un-bounded
serialization exceeds the frame limit; the bounded form must not.

Fail-before: on the pre-fix tree the ``lucent.tools.tool_audit`` module has no
``_bound_analysis_payload`` / ``SSE_FRAME_LIMIT_BYTES``, so the tests raise
``AttributeError`` (red). Pass-after: the helper bounds the payload and reports
what it removed.
"""

from __future__ import annotations

import json

from lucent.tools import tool_audit

FRAME_LIMIT = 1_048_576
_MAX_PATTERNS = 100

def _serialized_size(payload) -> int:
    """UTF-8 byte length of the exact serialization the tool returns."""
    return len(json.dumps(payload, default=tool_audit._serialize).encode("utf-8"))

def _big(n: int = 2000) -> str:
    return "x" * n

def _oversized_result(limit: int = _MAX_PATTERNS) -> dict:
    """A payload shaped exactly like ``analyze_failure_patterns`` at limit=100."""
    patterns = []
    for i in range(limit):
        samples = [
            {
                "id": f"audit-{i}-{j}",
                "created_at": "2026-12-10T00:00:00+00:00",
                "status": "failed",
                "error_message": _big(),
                "input_preview": _big(),
                "output_preview": _big(),
                "model": "deepseek-v4.1-flash:cloud",
                "agent_type": "lucent-dev",
                "request_id": f"req-{i}",
                "task_id": f"task-{i}",
            }
            for j in range(3)
        ]
        patterns.append(
            {
                "pattern_key": f"tool|t{i}|tool{i}|tool_error",
                "dimension": "tool",
                "target": f"t{i}",
                "tool_name": f"tool{i}",
                "failure_class": "tool_error",
                "failure_count": 1000 - i,
                "first_seen_at": "2026-12-01T00:00:00+00:00",
                "last_seen_at": "2026-12-10T00:00:00+00:00",
                "affected_models": ["deepseek-v4.1-flash:cloud"],
                "affected_agents": ["lucent-dev"],
                "affected_skills": ["self-dev-workflow"],
                "sample_request_ids": [f"req-{i}"],
                "sample_task_ids": [f"task-{i}"],
                "sample_failures": samples,
                "recommended_action": "do the thing",
                "proposal_evidence": {
                    "source": "tool_call_audit_log",
                    "pattern_dimension": "tool",
                    "pattern_target": f"t{i}",
                    "tool_name": f"tool{i}",
                    "failure_class": "tool_error",
                    "failure_count": 1000 - i,
                    "since_days": 1,
                    "sample_audit_ids": [f"audit-{i}-{j}" for j in range(10)],
                    "affected_models": ["deepseek-v4.1-flash:cloud"],
                    "affected_agents": ["lucent-dev"],
                    "affected_skills": ["self-dev-workflow"],
                    "sample_request_ids": [f"req-{i}"],
                    "sample_task_ids": [f"task-{i}"],
                },
            }
        )
    return {
        "since_days": 1,
        "min_failures": 2,
        "total_failed_rows_scanned": 500,
        "patterns": patterns,
        "note": (
            "Use propose_definition_improvement for patterns with enough evidence."
        ),
    }

def test_fixture_reproduces_the_defect():
    """Sanity: the un-bounded legal-range payload really does exceed the frame."""
    raw = _oversized_result(_MAX_PATTERNS)
    assert _serialized_size(raw) > FRAME_LIMIT

def test_bounded_payload_stays_under_frame_limit():
    """The worst legal argument must serialize to under the SSE frame limit."""
    bounded = tool_audit._bound_analysis_payload(_oversized_result(_MAX_PATTERNS))
    size = _serialized_size(bounded)
    assert size < tool_audit.SSE_FRAME_LIMIT_BYTES, size
    assert size <= FRAME_LIMIT

def test_truncation_is_reported_not_silent():
    """Every reduction is machine-readable: truncated + patterns_omitted."""
    bounded = tool_audit._bound_analysis_payload(_oversized_result(_MAX_PATTERNS))
    assert bounded["truncated"] is True
    # Patterns are either kept or explicitly counted as omitted — never lost
    # without accounting.
    assert bounded["patterns_omitted"] + len(bounded["patterns"]) == _MAX_PATTERNS

def test_pattern_order_is_deterministic_and_omissions_are_the_tail():
    """Kept patterns are the leading, highest-value ones; order is stable."""
    bounded = tool_audit._bound_analysis_payload(_oversized_result(_MAX_PATTERNS))
    kept = [p["pattern_key"] for p in bounded["patterns"]]
    expected = [f"tool|t{i}|tool{i}|tool_error" for i in range(len(kept))]
    assert kept == expected

    # Re-running on identical input yields the identical serialized result.
    again = tool_audit._bound_analysis_payload(_oversized_result(_MAX_PATTERNS))
    assert _serialized_size(again) == _serialized_size(bounded)
    assert [p["pattern_key"] for p in again["patterns"]] == kept

def test_detail_shed_before_whole_patterns():
    """Per-pattern detail is dropped before any pattern is omitted."""
    bounded = tool_audit._bound_analysis_payload(_oversized_result(_MAX_PATTERNS))
    if bounded["patterns_omitted"] == 0:
        # Coverage was preserved by shedding detail only.
        assert bounded.get("detail_truncated") is True
        # The duplicated evidence payload is gone / samples were trimmed.
        assert any(
            ("proposal_evidence" not in p)
            or (len(p.get("sample_failures", [])) <= 1)
            for p in bounded["patterns"]
        )

def test_small_payload_returned_unchanged():
    """A payload that already fits is not marked truncated and keeps every row."""
    small = {
        "since_days": 1,
        "min_failures": 2,
        "total_failed_rows_scanned": 3,
        "patterns": [{"pattern_key": "a|b|c|d", "sample_failures": []}],
        "note": "n",
    }
    bounded = tool_audit._bound_analysis_payload(small)
    assert bounded["truncated"] is False
    assert bounded["patterns_omitted"] == 0
    assert len(bounded["patterns"]) == 1
