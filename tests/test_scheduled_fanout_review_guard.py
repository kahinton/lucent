"""Regression: maintenance schedules must review, not fan out, on their review task.

Scheduled-work interception in the tracked-task dispatcher is keyed on the
``[Scheduled] <title>`` *request* title, not on the task. The daemon-created
post-completion review task lives on that same request, so a review dispatch
matched the Learning Extraction / Experience Compression branch and ran the
per-user fan-out instead of performing the review. The request then stayed in
``review`` with no decision (observed live 2026-11-20 on EC requests
d9cf9b55 and 43781f45).

The Cognitive Planning branch already guarded this with
``not self._is_request_review_task(task)``. These tests hold the same
invariant for the two memory-maintenance titles, in both directions:
a review task falls through to the normal review path, while a genuine
scheduled task still fans out.
"""

from uuid import UUID

import pytest

import daemon.daemon as daemon_module
from daemon.daemon import REQUEST_REVIEW_TASK_TITLE, LucentDaemon

TASK_ID = "11111111-1111-1111-1111-111111111111"
REQUEST_ID = "22222222-2222-2222-2222-222222222222"
ORG_ID = "33333333-3333-3333-3333-333333333333"
USER_ID = "44444444-4444-4444-4444-444444444444"
AGENT_ID = "55555555-5555-5555-5555-555555555555"

SCHEDULE_TITLES = ("Learning Extraction", "Experience Compression")


async def _dispatch(
    monkeypatch,
    *,
    request_title: str,
    task_title: str,
    agent_type: str = "memory",
):
    """Dispatch one task through _dispatch_tracked_tasks with a fake transport.

    Mocks stop just past the session boundary: the fan-out branch and the
    normal session path are both observable, and nothing real is executed.
    """
    daemon = LucentDaemon()
    calls: dict[str, list] = {
        "fanout": [],
        "sessions": [],
        "review_processing": [],
        "completed": [],
        "failed": [],
    }

    async def _pending():
        return [
            {
                "id": UUID(TASK_ID),
                "request_id": UUID(REQUEST_ID),
                "organization_id": UUID(ORG_ID),
                "title": task_title,
                "description": "Test description",
                "agent_type": agent_type,
                "requesting_user_id": UUID(USER_ID),
            }
        ]

    async def _claim(task_id, _instance_id=None):
        return {"id": task_id}

    async def _start(task_id, **_kwargs):
        return {"id": task_id}

    async def _release(task_id, **_kwargs):
        return {"id": task_id}

    async def _complete(task_id, result, **_kwargs):
        calls["completed"].append((task_id, result))
        return {"id": task_id}

    async def _fail(task_id, error, result=None, **_kwargs):
        calls["failed"].append((task_id, error, result))
        return {"id": task_id}

    async def _event(_task_id, _event_type, _detail=None, _metadata=None):
        return {"ok": True}

    async def _update_model_settings(_task_id, **_kwargs):
        return {"ok": True}

    async def _request_context(_request_id):
        return "", ""

    async def _request(_request_id):
        return {"id": _request_id, "title": request_title}

    async def _agent(**_kwargs):
        return {"id": AGENT_ID, "name": "memory", "content": "agent"}

    async def _empty(*_args, **_kwargs):
        return []

    async def _prompt(*_args, **_kwargs):
        return "system prompt"

    async def _noop(*_args, **_kwargs):
        return None

    async def _run_session(session_name, *_args, **_kwargs):
        calls["sessions"].append(session_name)
        daemon._session_terminal_outcomes[session_name] = {
            "completed": True,
            "error": None,
        }
        return "completed task output"

    async def _process_review(task, result):
        calls["review_processing"].append((task.get("title"), result))

    async def _fanout(**kwargs):
        calls["fanout"].append(kwargs)
        return "fan-out complete"

    async def _model_for_owner(**_kwargs):
        return "member-model", "test model"

    monkeypatch.setattr(daemon, "_ensure_request_review_tasks", _noop)
    monkeypatch.setattr(daemon, "_get_technical_context_for_request", _request_context)
    monkeypatch.setattr(daemon, "_validate_task_result", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(daemon, "run_session", _run_session)
    monkeypatch.setattr(daemon, "_process_request_review_task", _process_review)
    monkeypatch.setattr(daemon, "_run_memory_maintenance_fanout", _fanout)
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_pending_tasks", _pending)
    monkeypatch.setattr("daemon.daemon.RequestAPI.claim_task", _claim)
    monkeypatch.setattr(
        "daemon.daemon.RequestAPI.update_task_model_settings", _update_model_settings
    )
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_request_context", _request_context)
    monkeypatch.setattr("daemon.daemon.RequestAPI.get_request", _request)
    monkeypatch.setattr("daemon.daemon.RequestAPI.add_event", _event)
    monkeypatch.setattr("daemon.daemon.RequestAPI.start_task", _start)
    monkeypatch.setattr("daemon.daemon.RequestAPI.release_task", _release)
    monkeypatch.setattr("daemon.daemon.RequestAPI.complete_task", _complete)
    monkeypatch.setattr("daemon.daemon.RequestAPI.fail_task", _fail)
    monkeypatch.setattr("daemon.daemon.load_accessible_agent", _agent)
    monkeypatch.setattr("daemon.daemon.load_accessible_skills_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.load_accessible_mcp_servers_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.load_accessible_hooks_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.load_accessible_managed_tools_for_agent", _empty)
    monkeypatch.setattr("daemon.daemon.build_subagent_prompt", _prompt)
    monkeypatch.setattr("daemon.daemon._select_model_for_user", _model_for_owner)
    # Empty MCP_CONFIG skips scoped-key minting and leaves a grant-free
    # surface, which is all this branch test needs.
    monkeypatch.setattr(daemon_module, "MCP_CONFIG", {})

    await daemon._dispatch_tracked_tasks(max_tasks=1)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_title", SCHEDULE_TITLES)
async def test_review_task_on_scheduled_maintenance_request_does_not_fan_out(
    monkeypatch, schedule_title
):
    calls = await _dispatch(
        monkeypatch,
        request_title=f"[Scheduled] {schedule_title}",
        task_title=REQUEST_REVIEW_TASK_TITLE,
        agent_type="request-review",
    )

    assert calls["fanout"] == []
    assert calls["sessions"] != []
    assert calls["review_processing"] == [
        (REQUEST_REVIEW_TASK_TITLE, "completed task output")
    ]
    assert calls["failed"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_title", SCHEDULE_TITLES)
async def test_genuine_scheduled_maintenance_task_still_fans_out(
    monkeypatch, schedule_title
):
    calls = await _dispatch(
        monkeypatch,
        request_title=f"[Scheduled] {schedule_title}",
        task_title=f"Run {schedule_title}",
    )

    assert len(calls["fanout"]) == 1
    assert calls["fanout"][0]["schedule_title"] == schedule_title
    assert calls["sessions"] == []
    assert calls["completed"] == [(TASK_ID, "fan-out complete")]
