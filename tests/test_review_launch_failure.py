"""Review-task launch failures keep the cause on the request timeline.

A post-completion review that never launched (execve argv overflow, E2BIG) used
to leave its request at the generic ``no_recorded_decision`` marker with no
indication that a process-launch error caused it. The dispatcher now records
the launch reason before that reconciliation runs.
"""

from __future__ import annotations

import pytest

from daemon import daemon as daemon_module

_SDK_E2BIG = (
    "Failed to start Claude Code: [Errno 7] Argument list too long: "
    "'/usr/local/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude'"
)


def test_is_cli_launch_failure_recognizes_sdk_and_raw_errors():
    assert daemon_module._is_cli_launch_failure(_SDK_E2BIG)
    assert daemon_module._is_cli_launch_failure("[Errno 7] Argument list too long")
    assert daemon_module._is_cli_launch_failure("execve failed with E2BIG")
    assert not daemon_module._is_cli_launch_failure("model returned status 500")
    assert not daemon_module._is_cli_launch_failure(None)


@pytest.mark.asyncio
async def test_record_review_launch_failure_names_the_cause(monkeypatch):
    events: list[tuple] = []

    async def _add_event(task_id, event_type, detail=None, metadata=None):
        events.append((task_id, event_type, detail, metadata))
        return {"ok": True}

    monkeypatch.setattr(daemon_module.RequestAPI, "add_event", _add_event)

    await daemon_module._record_review_launch_failure(
        "task-1", {"title": "Post-completion review"}, _SDK_E2BIG
    )

    assert len(events) == 1
    task_id, event_type, detail, metadata = events[0]
    assert task_id == "task-1"
    # The same marker reconciliation looks for, so its generic
    # "no recorded decision" note cannot replace this reason.
    assert event_type == "request_review_manual_required"
    assert "could not launch" in detail
    assert "Argument list too long" in detail
    assert metadata["reason"] == "review_launch_failed"
    assert metadata["launch_failure"] is True


@pytest.mark.asyncio
async def test_record_review_launch_failure_ignores_unrelated_failures(monkeypatch):
    events: list[tuple] = []

    async def _add_event(*args, **kwargs):
        events.append((args, kwargs))
        return {"ok": True}

    monkeypatch.setattr(daemon_module.RequestAPI, "add_event", _add_event)

    # Not a launch failure.
    await daemon_module._record_review_launch_failure(
        "task-2", {"title": "Post-completion review"}, "model returned status 500"
    )
    # A launch failure on an ordinary task is not a review marker.
    await daemon_module._record_review_launch_failure(
        "task-3", {"title": "Ordinary task"}, _SDK_E2BIG
    )

    assert events == []
