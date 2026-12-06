"""Tests for first-class workflow behavior layered on schedules."""

import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.db.schedules import ScheduleRepository, webhook_secret_hash


@pytest_asyncio.fixture
async def workflow_cleanup(db_pool, test_organization):
    yield
    org_id = test_organization["id"]
    async with db_pool.acquire() as conn:
        req_ids = [
            row["id"]
            for row in await conn.fetch(
                "SELECT id FROM requests WHERE organization_id = $1",
                org_id,
            )
        ]
        if req_ids:
            task_ids = [
                row["id"]
                for row in await conn.fetch(
                    "SELECT id FROM tasks WHERE request_id = ANY($1)",
                    req_ids,
                )
            ]
            if task_ids:
                await conn.execute("DELETE FROM task_memories WHERE task_id = ANY($1)", task_ids)
                await conn.execute("DELETE FROM task_events WHERE task_id = ANY($1)", task_ids)
                await conn.execute("DELETE FROM task_outputs WHERE task_id = ANY($1)", task_ids)
            await conn.execute("DELETE FROM tasks WHERE request_id = ANY($1)", req_ids)
            await conn.execute(
                "UPDATE schedule_runs SET request_id = NULL WHERE request_id = ANY($1)",
                req_ids,
            )
            await conn.execute("DELETE FROM requests WHERE organization_id = $1", org_id)
        await conn.execute("DELETE FROM schedules WHERE organization_id = $1", org_id)
        await conn.execute(
            "DELETE FROM agent_definitions WHERE organization_id = $1 AND name = 'code'",
            org_id,
        )


async def _insert_code_agent(db_pool, org_id: str, user_id: str) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO agent_definitions (
                name, description, content, status, scope,
                organization_id, created_by, owner_user_id
            )
            VALUES (
                'code', 'test code agent', 'code agent content', 'active', 'instance',
                $1::uuid, $2::uuid, $2::uuid
            )
            ON CONFLICT (name, organization_id) DO UPDATE
            SET status = 'active', updated_at = now()
            """,
            org_id,
            user_id,
        )


@pytest.mark.asyncio
async def test_webhook_workflow_triggers_multi_action_request(
    db_pool,
    test_organization,
    test_user,
    workflow_cleanup,
):
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    await _insert_code_agent(db_pool, org_id, user_id)

    repo = ScheduleRepository(db_pool)
    secret = f"secret-{uuid4()}"
    workflow = await repo.create_schedule(
        title="Webhook triage",
        org_id=org_id,
        schedule_type="webhook",
        trigger_type="webhook",
        description="Handle inbound webhook events",
        created_by=user_id,
        webhook_secret_hash=webhook_secret_hash(secret),
        request_template={
            "title_prefix": "[Webhook]",
            "title": "{event_summary} for {workflow_title}",
            "description": "Process the incoming event: {event_summary}",
        },
        actions=[
            {
                "action_type": "task",
                "title": "Classify event",
                "description": "Classify the webhook and decide what follow-up is needed.",
                "agent_type": "code",
                "sequence_order": 0,
            },
            {
                "action_type": "task",
                "title": "Record follow-up",
                "description": "Create or record the follow-up artifact as a task output.",
                "agent_type": "code",
                "sequence_order": 0,
            },
        ],
        review_instructions="Confirm both task outputs are recorded before approval.",
    )

    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        denied = await client.post(
            f"/api/workflows/{workflow['id']}/webhook",
            headers={"X-Lucent-Workflow-Token": "wrong"},
            json={"action": "opened", "number": 123},
        )
        assert denied.status_code == 401

        accepted = await client.post(
            f"/api/workflows/{workflow['id']}/webhook",
            headers={
                "X-Lucent-Workflow-Token": secret,
                "X-Event-Type": "issue.opened",
            },
            json={"action": "opened", "number": 123},
        )

    assert accepted.status_code == 200
    payload = accepted.json()
    assert payload["request"]["title"] == "[Webhook] issue.opened for Webhook triage"
    assert len(payload["tasks"]) == 2

    async with db_pool.acquire() as conn:
        request = await conn.fetchrow(
            "SELECT title, description FROM requests WHERE organization_id = $1::uuid",
            org_id,
        )
        tasks = await conn.fetch(
            "SELECT title, sequence_order FROM tasks WHERE request_id = $1 ORDER BY sequence_order",
            payload["request"]["id"],
        )
        schedule = await conn.fetchrow(
            """SELECT status, run_count, next_run_at, webhook_last_received_at
               FROM schedules WHERE id = $1""",
            workflow["id"],
        )
        run_request_id = await conn.fetchval(
            """SELECT request_id FROM schedule_runs
               WHERE schedule_id = $1
               ORDER BY started_at DESC LIMIT 1""",
            workflow["id"],
        )

    assert request["title"] == "[Webhook] issue.opened for Webhook triage"
    assert "Confirm both task outputs" in request["description"]
    assert "issue.opened" in request["description"]
    assert [(t["title"], t["sequence_order"]) for t in tasks] == [
        ("Classify event", 0),
        ("Record follow-up", 0),
    ]
    assert schedule["status"] == "active"
    assert schedule["run_count"] == 1
    assert schedule["next_run_at"] is None
    assert schedule["webhook_last_received_at"] is not None
    assert str(run_request_id) == payload["request"]["id"]


@pytest.mark.asyncio
async def test_webhook_workflows_are_not_due_schedules(
    db_pool,
    test_organization,
    test_user,
    workflow_cleanup,
):
    repo = ScheduleRepository(db_pool)
    workflow = await repo.create_schedule(
        title="Webhook only",
        org_id=str(test_organization["id"]),
        schedule_type="webhook",
        trigger_type="webhook",
        created_by=str(test_user["id"]),
        webhook_secret_hash=webhook_secret_hash("secret"),
    )

    due = await repo.get_due_schedules(
        str(test_organization["id"]), user_id=str(test_user["id"])
    )
    assert str(workflow["id"]) not in {str(item["id"]) for item in due}
    assert workflow["next_run_at"] is None
    assert workflow["status"] == "active"


# ── Decision steps (decision-step agent + decision_config) ───────────────


async def _insert_decision_agent(db_pool, org_id: str, user_id: str) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO agent_definitions (
                name, description, content, status, scope,
                organization_id, created_by, owner_user_id
            )
            VALUES (
                'decision-step', 'test decision agent',
                'decision agent content', 'active', 'instance',
                $1::uuid, $2::uuid, $2::uuid
            )
            ON CONFLICT (name, organization_id) DO UPDATE
            SET status = 'active', updated_at = now()
            """,
            org_id,
            user_id,
        )


_GATE_CONTRACT = {
    "json_schema": {
        "type": "object",
        "required": ["should_act"],
        "properties": {"should_act": {"type": "boolean"}},
    },
    "gate": {"path": "should_act", "stop_value": False, "action": "stop_flow"},
}


_DECISION_CONFIG = {
    "questions": [
        {
            "name": "report_complete",
            "type": "noul",
            "instructions": "The prior step finished the audit.",
        }
    ],
    "threshold_policy": {"questions": {"report_complete": {"min": 0.6}}, "on_fail": "fail_task"},
}


@pytest.mark.asyncio
async def test_workflow_decision_step_materializes_as_task(
    db_pool,
    test_organization,
    test_user,
    workflow_cleanup,
):
    """A workflow decision action creates a decision-step task with config."""
    from lucent.api.routers.schedules import _trigger_schedule_execution

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    await _insert_code_agent(db_pool, org_id, user_id)
    await _insert_decision_agent(db_pool, org_id, user_id)

    repo = ScheduleRepository(db_pool)
    workflow = await repo.create_schedule(
        title="Decision workflow",
        org_id=org_id,
        schedule_type="webhook",
        trigger_type="webhook",
        description="Run an agent then a decision gate.",
        created_by=user_id,
        webhook_secret_hash=webhook_secret_hash("dsecret"),
        request_template={
            "title_prefix": "[Workflow]",
            "title": "Decision run",
            "description": "Two-stage run.",
        },
        actions=[
            {
                "action_type": "task",
                "title": "Do the work",
                "description": "Produce the audit.",
                "agent_type": "code",
                "sequence_order": 0,
            },
            {
                "action_type": "task",
                "title": "Gate the audit",
                "description": "Score the audit output.",
                "agent_type": "decision-step",
                "sequence_order": 1,
                "decision_config": _DECISION_CONFIG,
            },
        ],
        review_instructions="Check outputs.",
    )

    result = await _trigger_schedule_execution(workflow["id"], None, pool=db_pool, force=True)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, agent_type, sequence_order, decision_config, model
               FROM tasks WHERE request_id = $1 ORDER BY sequence_order""",
            result["request"]["id"],
        )
    by_agent = {row["agent_type"]: dict(row) for row in rows}
    assert "decision-step" in by_agent
    decision_task = by_agent["decision-step"]
    assert str(decision_task["sequence_order"]) == str(1)
    stored = decision_task["decision_config"]
    stored = json.loads(stored) if isinstance(stored, str) else stored
    assert stored == _DECISION_CONFIG
    # A decision step never inherits the schedule's model default — pinned
    # (cleared here since no override was authored either).
    assert decision_task.get("model") in (None, "")


@pytest.mark.asyncio
async def test_workflow_decision_step_raises_on_bad_config(
    db_pool,
    test_organization,
    test_user,
    workflow_cleanup,
):
    """Authoring-time misses surface at trigger as a run failure (RuntimeError)."""
    from lucent.api.routers.schedules import _trigger_schedule_execution
    from lucent.db.requests import validate_decision_config

    # Invalid shape (choice question thresholded) — authoring surfaces reject
    # it before storage; a direct repo write must still fail the run loud.
    bad = {
        "questions": [
            {
                "name": "route",
                "type": "choice",
                "instructions": "pick",
                "criteria": {"a": "", "b": ""},
            }
        ],
        "threshold_policy": {"questions": {"route": 0.5}},
    }
    with pytest.raises(ValueError):
        validate_decision_config(bad)

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    await _insert_decision_agent(db_pool, org_id, user_id)
    repo = ScheduleRepository(db_pool)
    workflow = await repo.create_schedule(
        title="Bad decision workflow",
        org_id=org_id,
        schedule_type="webhook",
        trigger_type="webhook",
        description="Should fail at trigger.",
        created_by=user_id,
        webhook_secret_hash=webhook_secret_hash("dsecret2"),
        request_template={"title": "Decision run bad"},
        actions=[
            {
                "action_type": "task",
                "title": "Gate it",
                "description": "Bad config stored directly.",
                "agent_type": "decision-step",
                "sequence_order": 0,
                "decision_config": bad,
            },
        ],
        review_instructions="x",
    )
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await _trigger_schedule_execution(workflow["id"], None, pool=db_pool, force=True)
    # A direct repo write bypasses authoring validation; the run fails loud
    # (500 with the underlying cause) after advancing the run record.
    assert exc_info.value.status_code == 500
    assert "invalid decision_config" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_workflow_action_authoring_rejects_malformed_gate(
    db_pool, test_organization, test_user
):
    """The schedule authoring surface validates the gate stored on an action.

    A workflow action's payload is stored verbatim and expanded at fire time,
    so the save-time validator must give the same answer as task creation.
    """
    from lucent.db.schedules import validate_task_action_kinds

    malformed = {
        **_GATE_CONTRACT,
        "gate": {"path": "should_act", "stop_value": False, "action": "ignore"},
    }
    with pytest.raises(ValueError) as excinfo:
        await validate_task_action_kinds(
            [
                {
                    "action_type": "task",
                    "title": "Decide",
                    "agent_type": "code",
                    "output_contract": malformed,
                }
            ],
            pool=db_pool,
            organization_id=str(test_organization["id"]),
            user_id=str(test_user["id"]),
        )

    message = str(excinfo.value)
    assert "Workflow action 'Decide'" in message
    assert "Invalid output_contract.gate.action 'ignore'" in message
    assert "Must be one of: stop_flow" in message


@pytest.mark.asyncio
async def test_workflow_action_gate_expands_into_task_unchanged(
    db_pool,
    test_organization,
    test_user,
    workflow_cleanup,
):
    """A gate authored on a workflow action survives schedule expansion."""
    from lucent.api.routers.schedules import _trigger_schedule_execution

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    await _insert_code_agent(db_pool, org_id, user_id)

    workflow = await ScheduleRepository(db_pool).create_schedule(
        title="Gated workflow",
        org_id=org_id,
        schedule_type="webhook",
        trigger_type="webhook",
        description="A workflow whose step carries a flow gate.",
        created_by=user_id,
        webhook_secret_hash=webhook_secret_hash("gsecret"),
        request_template={"title": "Gated run"},
        actions=[
            {
                "action_type": "task",
                "title": "Decide whether to act",
                "description": "Produce the decision payload.",
                "agent_type": "code",
                "sequence_order": 0,
                "output_contract": _GATE_CONTRACT,
            }
        ],
        review_instructions="Check the gate output.",
    )

    result = await _trigger_schedule_execution(
        workflow["id"], None, pool=db_pool, force=True
    )

    assert len(result["tasks"]) == 1
    stored = result["tasks"][0]["output_contract"]
    stored = json.loads(stored) if isinstance(stored, str) else stored
    assert stored == _GATE_CONTRACT


@pytest.mark.asyncio
async def test_workflow_action_malformed_gate_fails_trigger_loud(
    db_pool,
    test_organization,
    test_user,
    workflow_cleanup,
):
    """A malformed gate stored directly (bypassing authoring) fails the run.

    Creation re-validates the action payload, so a gate that slipped past the
    save-time validator can never be silently stored-and-ignored at fire time.
    """
    from fastapi import HTTPException

    from lucent.api.routers.schedules import _trigger_schedule_execution

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    await _insert_code_agent(db_pool, org_id, user_id)
    malformed = {
        **_GATE_CONTRACT,
        "gate": {"path": "", "stop_value": False},
    }

    workflow = await ScheduleRepository(db_pool).create_schedule(
        title="Bad gate workflow",
        org_id=org_id,
        schedule_type="webhook",
        trigger_type="webhook",
        description="Should fail at trigger.",
        created_by=user_id,
        webhook_secret_hash=webhook_secret_hash("gsecret2"),
        request_template={"title": "Bad gate run"},
        actions=[
            {
                "action_type": "task",
                "title": "Bad gate",
                "description": "Malformed gate stored directly.",
                "agent_type": "code",
                "sequence_order": 0,
                "output_contract": malformed,
            }
        ],
        review_instructions="x",
    )

    with pytest.raises(HTTPException) as excinfo:
        await _trigger_schedule_execution(
            workflow["id"], None, pool=db_pool, force=True
        )

    assert excinfo.value.status_code == 500
    assert "output_contract.gate.path must be a non-empty string" in str(
        excinfo.value.detail
    )


def test_workflow_decision_validator_rejects_on_create(monkeypatch):
    """REST create/update surfaces reject decision actions with bad configs."""
    from fastapi import HTTPException

    from lucent.api.routers.schedules import _validate_workflow_decision_actions

    good = {
        "action_type": "task",
        "title": "Gate",
        "agent_type": "decision-step",
        "sequence_order": 0,
        "decision_config": _DECISION_CONFIG,
    }
    _validate_workflow_decision_actions([good])

    bad = {**good, "decision_config": {"questions": []}}
    with pytest.raises(HTTPException) as exc_info:
        _validate_workflow_decision_actions([bad])
    assert exc_info.value.status_code == 422
    assert "Gate" in str(exc_info.value.detail)
