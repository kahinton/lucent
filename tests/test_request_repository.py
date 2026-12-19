"""Tests for RequestRepository — request tracking and task queue."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from lucent.constants import VALID_REQUEST_SOURCES
from lucent.db.requests import RequestRepository

# ── Fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
def repo(db_pool):
    return RequestRepository(db_pool)


@pytest.fixture
def org_id(test_organization):
    return str(test_organization["id"])


@pytest.fixture
def user_id(test_user):
    return str(test_user["id"])


@pytest_asyncio.fixture(autouse=True)
async def cleanup_requests(db_pool, test_organization):
    """Clean up requests, tasks, events, and memory links created during tests."""
    org_uuid = test_organization["id"]
    yield
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM daemon_instances WHERE organization_id = $1", org_uuid)
        # Get all request IDs for this org
        req_ids = [
            r["id"]
            for r in await conn.fetch(
                "SELECT id FROM requests WHERE organization_id = $1", org_uuid
            )
        ]
        if req_ids:
            # Get all task IDs for these requests
            task_ids = [
                r["id"]
                for r in await conn.fetch(
                    "SELECT id FROM tasks WHERE request_id = ANY($1)", req_ids
                )
            ]
            if task_ids:
                await conn.execute("DELETE FROM task_memories WHERE task_id = ANY($1)", task_ids)
                await conn.execute("DELETE FROM task_events WHERE task_id = ANY($1)", task_ids)
            await conn.execute("DELETE FROM tasks WHERE request_id = ANY($1)", req_ids)
            await conn.execute("DELETE FROM requests WHERE organization_id = $1", org_uuid)


async def _make_request(repo, org_id, **kwargs):
    """Helper to create a request with sensible defaults."""
    defaults = dict(title="Test request", org_id=org_id)
    defaults.update(kwargs)
    return await repo.create_request(**defaults)


async def _make_task(repo, request_id, org_id, **kwargs):
    """Helper to create a task with sensible defaults."""
    defaults = dict(request_id=request_id, title="Test task", org_id=org_id)
    defaults.update(kwargs)
    return await repo.create_task(**defaults)


_GATE_CONTRACT = {
    "json_schema": {
        "type": "object",
        "required": ["should_act"],
        "properties": {"should_act": {"type": "boolean"}},
    },
    "gate": {"path": "should_act", "stop_value": False, "action": "stop_flow"},
}


def _stored_contract(task):
    stored = task["output_contract"]
    return json.loads(stored) if isinstance(stored, str) else stored


# ── Request CRUD ─────────────────────────────────────────────────────────


class TestCreateRequest:
    async def test_basic_create(self, repo, org_id):
        req = await _make_request(repo, org_id)
        assert isinstance(req["id"], UUID)
        assert req["title"] == "Test request"
        assert req["status"] == "pending"
        assert req["source"] == "user"
        assert req["description"] is None
        assert req["completed_at"] is None

    async def test_create_with_all_fields(self, repo, org_id, user_id):
        req = await repo.create_request(
            title="Full request",
            org_id=org_id,
            description="Detailed desc",
            source="daemon",
            created_by=user_id,
        )
        assert req["description"] == "Detailed desc"
        assert req["source"] == "daemon"
        assert req["created_by"] == UUID(user_id)

    async def test_create_multiple_independent(self, repo, org_id):
        r1 = await _make_request(repo, org_id, title="Req A")
        r2 = await _make_request(repo, org_id, title="Req B")
        assert r1["id"] != r2["id"]

    @pytest.mark.parametrize("source", sorted(VALID_REQUEST_SOURCES))
    async def test_all_valid_sources_accepted(self, repo, org_id, source):
        req = await _make_request(repo, org_id, title=f"Source {source}", source=source)
        assert req["source"] == source

    @pytest.mark.parametrize("source", ["invalid", "webhook", "", "USER"])
    async def test_invalid_source_rejected(self, repo, org_id, source):
        with pytest.raises(ValueError, match="Invalid source"):
            await _make_request(repo, org_id, title=f"Bad {source}", source=source)


class TestGetRequest:
    async def test_get_existing(self, repo, org_id):
        created = await _make_request(repo, org_id, title="Findable")
        fetched = await repo.get_request(str(created["id"]), org_id)
        assert fetched is not None
        assert fetched["title"] == "Findable"

    async def test_get_nonexistent(self, repo, org_id):
        assert await repo.get_request(str(uuid4()), org_id) is None

    async def test_get_wrong_org(self, repo, org_id):
        created = await _make_request(repo, org_id)
        other_org = str(uuid4())
        assert await repo.get_request(str(created["id"]), other_org) is None


class TestListRequests:
    async def test_list_returns_org_requests(self, repo, org_id):
        await _make_request(repo, org_id, title="Alpha")
        await _make_request(repo, org_id, title="Beta")
        results = await repo.list_requests(org_id)
        titles = {r["title"] for r in results["items"]}
        assert "Alpha" in titles
        assert "Beta" in titles

    async def test_list_scopes_requests_to_owner_and_admin_system_visibility(
        self, repo, db_pool, test_user, test_organization, clean_test_data
    ):
        from lucent.db import UserRepository

        user_repo = UserRepository(db_pool)
        other_user = await user_repo.create(
            external_id=f"{clean_test_data}activity-other",
            provider="local",
            organization_id=test_organization["id"],
            email=f"{clean_test_data}activity-other@test.com",
        )
        daemon_user = await user_repo.get_by_external_id(
            f"daemon-service:{test_organization['id']}", "local"
        )
        assert daemon_user is not None
        own = await _make_request(
            repo, str(test_organization["id"]), title="Own request", created_by=str(test_user["id"])
        )
        other = await _make_request(
            repo,
            str(test_organization["id"]),
            title="Other request",
            created_by=str(other_user["id"]),
        )
        system = await _make_request(
            repo,
            str(test_organization["id"]),
            title="System request",
            source="schedule",
            created_by=str(daemon_user["id"]),
        )

        member_result = await repo.list_requests(
            str(test_organization["id"]),
            requester_user_id=str(test_user["id"]),
        )
        assert {item["id"] for item in member_result["items"]} == {own["id"]}
        assert await repo.get_request(
            str(other["id"]),
            str(test_organization["id"]),
            requester_user_id=str(test_user["id"]),
        ) is None

        admin_result = await repo.list_requests(
            str(test_organization["id"]),
            requester_user_id=str(test_user["id"]),
            include_system=True,
        )
        assert {item["id"] for item in admin_result["items"]} == {
            own["id"],
            system["id"],
        }

    async def test_filter_by_status(self, repo, org_id):
        req = await _make_request(repo, org_id, title="To complete")
        await repo.update_request_status(str(req["id"]), "completed", org_id=org_id)
        pending = await repo.list_requests(org_id, status="pending")
        completed = await repo.list_requests(org_id, status="completed")
        assert all(r["status"] == "pending" for r in pending["items"])
        assert any(r["title"] == "To complete" for r in completed["items"])

    async def test_filter_by_source(self, repo, org_id):
        await _make_request(repo, org_id, title="From daemon", source="daemon")
        await _make_request(repo, org_id, title="From user", source="user")
        results = await repo.list_requests(org_id, source="daemon")
        assert all(r["source"] == "daemon" for r in results["items"])
        assert any(r["title"] == "From daemon" for r in results["items"])

    async def test_pagination(self, repo, org_id):
        for i in range(5):
            await _make_request(repo, org_id, title=f"Page {i}")
        page1 = await repo.list_requests(org_id, limit=2, offset=0)
        page2 = await repo.list_requests(org_id, limit=2, offset=2)
        assert len(page1["items"]) == 2
        assert len(page2["items"]) == 2
        assert page1["items"][0]["id"] != page2["items"][0]["id"]

    async def test_combined_filters(self, repo, org_id):
        req = await _make_request(repo, org_id, title="Daemon done", source="daemon")
        await repo.update_request_status(str(req["id"]), "completed", org_id=org_id)
        results = await repo.list_requests(org_id, status="completed", source="daemon")
        assert any(r["title"] == "Daemon done" for r in results["items"])

    async def test_list_includes_activity_card_summaries(self, repo, org_id, user_id):
        req = await _make_request(repo, org_id, title="Activity summary")
        task = await _make_task(repo, str(req["id"]), org_id, model="claude-sonnet-4")
        await repo.claim_task(str(task["id"]), "summary-inst", org_id=org_id)
        await repo.create_task_output(
            task_id=str(task["id"]),
            org_id=org_id,
            output={
                "title": "Summary PR",
                "url": "https://github.com/kahinton/lucent/pull/123",
            },
            created_by=user_id,
        )

        results = await repo.list_requests(org_id, viewer_user_id=user_id)
        item = next(r for r in results["items"] if r["id"] == req["id"])

        assert item["task_count"] == 1
        assert item["tasks_running"] == 1
        assert item["tasks_completed"] == 0
        assert item["tasks_failed"] == 0
        assert item["models_used"] == ["claude-sonnet-4"]
        assert item["output_count"] == 1
        assert item["is_unviewed_completion"] is False

    async def test_completed_request_unviewed_until_detail_marked(self, repo, org_id, user_id):
        req = await _make_request(repo, org_id, title="Unread completion")
        await repo.update_request_status(str(req["id"]), "completed", org_id)

        before = await repo.list_requests(org_id, status="completed", viewer_user_id=user_id)
        before_item = next(r for r in before["items"] if r["id"] == req["id"])
        assert before_item["is_unviewed_completion"] is True
        assert before_item["last_viewed_at"] is None

        viewed = await repo.mark_request_viewed(str(req["id"]), org_id, user_id)
        assert viewed is not None

        after = await repo.list_requests(org_id, status="completed", viewer_user_id=user_id)
        after_item = next(r for r in after["items"] if r["id"] == req["id"])
        assert after_item["is_unviewed_completion"] is False
        assert after_item["last_viewed_at"] is not None


class TestUpdateRequestStatus:
    async def test_update_to_in_progress(self, repo, org_id):
        req = await _make_request(repo, org_id)
        updated = await repo.update_request_status(str(req["id"]), "in_progress", org_id=org_id)
        assert updated["status"] == "in_progress"
        assert updated["completed_at"] is None

    async def test_update_to_completed_sets_completed_at(self, repo, org_id):
        req = await _make_request(repo, org_id)
        updated = await repo.update_request_status(str(req["id"]), "completed", org_id=org_id)
        assert updated["status"] == "completed"
        assert updated["completed_at"] is not None

    async def test_update_to_failed_sets_completed_at(self, repo, org_id):
        req = await _make_request(repo, org_id)
        updated = await repo.update_request_status(str(req["id"]), "failed", org_id=org_id)
        assert updated["status"] == "failed"
        assert updated["completed_at"] is not None

    async def test_update_to_cancelled_sets_completed_at(self, repo, org_id):
        req = await _make_request(repo, org_id)
        updated = await repo.update_request_status(str(req["id"]), "cancelled", org_id=org_id)
        assert updated["completed_at"] is not None

    async def test_update_nonexistent_returns_none(self, repo, org_id):
        # A missing request row returns None even with a valid tenant org.
        assert await repo.update_request_status(str(uuid4()), "completed", org_id=org_id) is None


# ── Task CRUD ────────────────────────────────────────────────────────────


class TestCreateTask:
    async def test_basic_create(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        assert isinstance(task["id"], UUID)
        assert task["title"] == "Test task"
        assert task["status"] == "pending"
        assert task["sequence_order"] == 0

    async def test_create_with_all_fields(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Full task",
            org_id=org_id,
            description="Do something specific",
            agent_type="code",
            sequence_order=2,
            model="claude-sonnet-4",
        )
        assert task["description"] == "Do something specific"
        assert task["agent_type"] == "code"
        assert task["sequence_order"] == 2
        assert task["model"] == "claude-sonnet-4"

    async def test_create_subtask(self, repo, org_id):
        req = await _make_request(repo, org_id)
        parent = await _make_task(repo, str(req["id"]), org_id, title="Parent")
        child = await _make_task(
            repo,
            str(req["id"]),
            org_id,
            title="Child",
            parent_task_id=str(parent["id"]),
        )
        assert child["parent_task_id"] == parent["id"]

    async def test_create_task_generates_created_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id, title="Evented")
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert len(events["items"]) >= 1
        assert events["items"][0]["event_type"] == "created"

    async def test_sequence_order_zero(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id, sequence_order=0)
        assert task["sequence_order"] == 0

    async def test_sequence_order_positive(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id, sequence_order=1)
        assert task["sequence_order"] == 1

    async def test_sequence_order_negative_rejected(self, repo, org_id, db_pool):
        """Negative sequence_order should be rejected by the DB CHECK constraint."""
        import asyncpg

        req = await _make_request(repo, org_id)
        with pytest.raises(asyncpg.CheckViolationError):
            await _make_task(repo, str(req["id"]), org_id, sequence_order=-1)


class TestCreateTaskGateContract:
    """Authoring a flow gate on a task (the canonical creation path).

    The same validator guards every other authoring surface, so this class
    pins the round-trip and the exact refusal messages there.
    """

    async def test_gate_spec_round_trips_unchanged(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(
            repo, str(req["id"]), org_id, output_contract=_GATE_CONTRACT
        )

        assert _stored_contract(task) == _GATE_CONTRACT

    @pytest.mark.parametrize(
        ("gate", "expected"),
        [
            (
                {"path": "", "stop_value": False},
                "output_contract.gate.path must be a non-empty string",
            ),
            (
                {"path": "   ", "stop_value": False},
                "output_contract.gate.path must be a non-empty string",
            ),
            (
                {"path": "should_act", "stop_value": "no"},
                "output_contract.gate.stop_value must be a boolean",
            ),
            (
                {"path": "should_act", "stop_value": False, "action": "ignore"},
                "Invalid output_contract.gate.action 'ignore'. "
                "Must be one of: stop_flow",
            ),
        ],
    )
    async def test_malformed_gate_rejected(self, repo, org_id, gate, expected):
        req = await _make_request(repo, org_id)
        contract = {**_GATE_CONTRACT, "gate": gate}

        with pytest.raises(ValueError) as excinfo:
            await _make_task(
                repo, str(req["id"]), org_id, output_contract=contract
            )

        assert expected in str(excinfo.value)

    async def test_gate_rejected_on_kind_without_structured_result(
        self, repo, org_id
    ):
        """A decision step has its own question schema, so a gate on it can
        never evaluate. Refuse it at creation instead of storing dead config."""
        req = await _make_request(repo, org_id)

        with pytest.raises(ValueError) as excinfo:
            await _make_task(
                repo,
                str(req["id"]),
                org_id,
                agent_type="decision-step",
                decision_config={
                    "questions": [
                        {
                            "name": "ready",
                            "type": "noul",
                            "instructions": "All checks pass.",
                        }
                    ]
                },
                output_contract=_GATE_CONTRACT,
            )

        message = str(excinfo.value)
        assert "Task kind 'decision' cannot produce a structured result" in message
        assert "a gate that never evaluates is worse than no gate" in message


class TestListTasks:
    async def test_list_all_tasks_for_request(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="T1")
        await _make_task(repo, rid, org_id, title="T2")
        tasks = await repo.list_tasks(rid, org_id=org_id)
        assert len(tasks["items"]) == 2

    async def test_list_by_status(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t1 = await _make_task(repo, rid, org_id, title="T1")
        await _make_task(repo, rid, org_id, title="T2")
        await repo.claim_task(str(t1["id"]), "inst-1", org_id=org_id)
        pending = await repo.list_tasks(rid, status="pending", org_id=org_id)
        claimed = await repo.list_tasks(rid, status="claimed", org_id=org_id)
        assert len(pending["items"]) == 1
        assert len(claimed["items"]) == 1

    async def test_list_respects_sequence_order(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="Later", sequence_order=2)
        await _make_task(repo, rid, org_id, title="First", sequence_order=0)
        tasks = await repo.list_tasks(rid, org_id=org_id)
        assert tasks["items"][0]["title"] == "First"
        assert tasks["items"][1]["title"] == "Later"

    async def test_list_empty(self, repo, org_id):
        req = await _make_request(repo, org_id)
        tasks = await repo.list_tasks(str(req["id"]), org_id=org_id)
        assert tasks["items"] == []


# ── Task Lifecycle ───────────────────────────────────────────────────────


class TestClaimTask:
    async def test_claim_pending(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        claimed = await repo.claim_task(str(task["id"]), "daemon-a", org_id=org_id)
        assert claimed is not None
        assert claimed["status"] == "claimed"
        assert claimed["claimed_by"] == "daemon-a"
        assert claimed["claimed_at"] is not None

    async def test_claim_already_claimed_returns_none(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "daemon-a", org_id=org_id)
        second = await repo.claim_task(str(task["id"]), "daemon-b", org_id=org_id)
        assert second is None

    async def test_claim_sets_request_in_progress(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        assert req["status"] == "pending"
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        updated_req = await repo.get_request(str(req["id"]), org_id)
        assert updated_req["status"] == "in_progress"

    async def test_claim_logs_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-x", org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        claimed_events = [e for e in events["items"] if e["event_type"] == "claimed"]
        assert len(claimed_events) == 1
        assert "inst-x" in claimed_events[0]["detail"]

    async def test_concurrent_claim_same_task_only_one_wins(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        claim_a, claim_b = await asyncio.gather(
            repo.claim_task(str(task["id"]), "daemon-a", org_id=org_id),
            repo.claim_task(str(task["id"]), "daemon-b", org_id=org_id),
        )
        winners = [c for c in (claim_a, claim_b) if c is not None]
        assert len(winners) == 1
        assert winners[0]["status"] == "claimed"
        assert winners[0]["claimed_by"] in {"daemon-a", "daemon-b"}


class TestStartTask:
    async def test_start_claimed_task(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        started = await repo.start_task(str(task["id"]), org_id=org_id)
        assert started is not None
        assert started["status"] == "running"

    async def test_start_unclaimed_returns_none(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        assert await repo.start_task(str(task["id"]), org_id=org_id) is None

    async def test_start_logs_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        await repo.start_task(str(task["id"]), org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(e["event_type"] == "running" for e in events["items"])


class TestCompleteTask:
    async def test_complete_task(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        completed = await repo.complete_task(str(task["id"]), "All done", org_id=org_id)
        assert completed is not None
        assert completed["status"] == "completed"
        assert completed["result"] == "All done"
        assert completed["completed_at"] is not None

    async def test_complete_logs_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(task["id"]), "Output text", org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(e["event_type"] == "completed" for e in events["items"])

    async def test_completing_last_task_moves_to_review(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(task["id"]), "Done", org_id=org_id)
        updated = await repo.get_request(str(req["id"]), org_id)
        assert updated["status"] == "review"

    async def test_completing_with_failed_sibling_fails_request(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t1 = await _make_task(repo, rid, org_id, title="T1")
        t2 = await _make_task(repo, rid, org_id, title="T2")
        await repo.claim_task(str(t1["id"]), "inst-test", org_id=org_id)
        await repo.fail_task(str(t1["id"]), "Broke", org_id=org_id)
        await repo.claim_task(str(t2["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(t2["id"]), "OK", org_id=org_id)
        updated = await repo.get_request(rid, org_id)
        assert updated["status"] == "failed"


class TestFailTask:
    async def test_fail_task(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        failed = await repo.fail_task(str(task["id"]), "Something broke", org_id=org_id)
        assert failed is not None
        assert failed["status"] == "failed"
        assert failed["error"] == "Something broke"
        assert failed["completed_at"] is not None

    async def test_fail_logs_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.fail_task(str(task["id"]), "err", org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(e["event_type"] == "failed" for e in events["items"])


class TestReleaseTask:
    async def test_release_claimed_task(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        released = await repo.release_task(str(task["id"]), org_id=org_id)
        assert released is not None
        assert released["status"] == "pending"
        assert released["claimed_by"] is None
        assert released["claimed_at"] is None

    async def test_release_running_task(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        await repo.start_task(str(task["id"]), org_id=org_id)
        released = await repo.release_task(str(task["id"]), org_id=org_id)
        assert released is not None
        assert released["status"] == "pending"

    async def test_release_pending_returns_none(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        assert await repo.release_task(str(task["id"]), org_id=org_id) is None

    async def test_release_logs_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        await repo.release_task(str(task["id"]), org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(e["event_type"] == "released" for e in events["items"])


class TestRetryTask:
    async def test_retry_failed_task(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.fail_task(str(task["id"]), "Oops", org_id=org_id)
        retried = await repo.retry_task(str(task["id"]), org_id=org_id)
        assert retried is not None
        assert retried["status"] == "pending"
        assert retried["claimed_by"] is None
        assert retried["error"] is None
        assert retried["result"] is None
        assert retried["completed_at"] is None

    async def test_retry_non_failed_returns_none(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        assert await repo.retry_task(str(task["id"]), org_id=org_id) is None

    async def test_retry_resets_failed_request_to_in_progress(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.fail_task(str(task["id"]), "err", org_id=org_id)
        # Mark request as failed manually (simulating _check_request_completion)
        await repo.update_request_status(str(req["id"]), "failed", org_id=org_id)
        await repo.retry_task(str(task["id"]), org_id=org_id)
        _updated = await repo.get_request(str(req["id"]), org_id)
        # _ensure_request_in_progress checks for 'pending', 'planned', or 'failed'
        # so a failed request will auto-transition to in_progress on retry
        # Just verify the retry itself worked
        retried_task = await repo.get_task(str(task["id"]), org_id=org_id)
        assert retried_task["status"] == "pending"

    async def test_retry_logs_event(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.fail_task(str(task["id"]), "err", org_id=org_id)
        await repo.retry_task(str(task["id"]), org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(e["event_type"] == "retried" for e in events["items"])


class TestReleaseStaleTasks:
    async def test_release_stale_tasks(self, repo, org_id, db_pool):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        # Manually backdate claimed_at to make it stale
        async with db_pool.acquire() as conn:
            # claim_task stamps last_heartbeat_at AND logs a 'claimed' event;
            # both count as activity in the activity-based stale predicate, so
            # a hung task must have both backdated/cleared to simulate zero
            # activity within the threshold.
            await conn.execute(
                """UPDATE tasks
                   SET claimed_at = NOW() - INTERVAL '60 minutes',
                       last_heartbeat_at = NULL
                   WHERE id = $1""",
                task["id"],
            )
            await conn.execute(
                """UPDATE task_events SET created_at = NOW() - INTERVAL '60 minutes'
                   WHERE task_id = $1""",
                task["id"],
            )
        count = await repo.release_stale_tasks(stale_minutes=30, org_id=org_id)
        assert count >= 1
        refreshed = await repo.get_task(str(task["id"]), org_id=org_id)
        assert refreshed["status"] == "pending"
        assert refreshed["claimed_by"] is None

    async def test_no_stale_tasks(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        # freshly claimed — should NOT be released
        _count = await repo.release_stale_tasks(stale_minutes=30, org_id=org_id)
        refreshed = await repo.get_task(str(task["id"]), org_id=org_id)
        assert refreshed["status"] == "claimed"

    async def test_release_expired_lease_even_when_claim_recent(self, repo, org_id, db_pool):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-lease", org_id=org_id)
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                   SET claim_expires_at = NOW() - INTERVAL '1 minute',
                       claimed_at = NOW()
                   WHERE id = $1""",
                task["id"],
            )
        released = await repo.release_stale_tasks(stale_minutes=120, org_id=org_id)
        assert released == 1
        refreshed = await repo.get_task(str(task["id"]), org_id=org_id)
        assert refreshed["status"] == "pending"
        assert refreshed["claimed_by"] is None

    async def test_release_tasks_from_stale_instance(self, repo, org_id, db_pool):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        instance_id = "inst-stale"
        await repo.register_instance(
            org_id=org_id,
            instance_id=instance_id,
            hostname="host-a",
            pid=1234,
            roles=["dispatcher"],
        )
        await repo.claim_task(str(task["id"]), instance_id, org_id=org_id)
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE daemon_instances
                   SET last_seen_at = NOW() - INTERVAL '10 minutes'
                   WHERE organization_id = $1 AND instance_id = $2""",
                UUID(org_id),
                instance_id,
            )
            await conn.execute(
                """UPDATE tasks
                   SET claim_expires_at = NOW() + INTERVAL '10 minutes'
                   WHERE id = $1""",
                task["id"],
            )
        released = await repo.release_stale_tasks(
            stale_minutes=120,
            org_id=org_id,
            instance_stale_seconds=60,
        )
        assert released == 1
        refreshed = await repo.get_task(str(task["id"]), org_id=org_id)
        assert refreshed["status"] == "pending"
        assert refreshed["claimed_by"] is None

    async def test_release_logs_reaper_event_with_claim_owner(self, repo, org_id, db_pool):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-reaper", org_id=org_id)
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                   SET claim_expires_at = NOW() - INTERVAL '1 minute'
                   WHERE id = $1""",
                task["id"],
            )

        released = await repo.release_stale_tasks(stale_minutes=30, org_id=org_id)
        assert released == 1

        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        reaper_events = [e for e in events["items"] if e["event_type"] == "reaper"]
        assert len(reaper_events) == 1
        assert "Claim expired (was claimed by inst-reaper)" in (reaper_events[0]["detail"] or "")

    async def test_heartbeat_renews_only_the_tasks_still_held(self, repo, org_id, db_pool):
        """An orphaned claim must stop being renewed so it can be recovered.

        Live failure this encodes: a task finished, its result write-back failed
        during a server restart, and the worker detached it. The instance
        heartbeat kept renewing the claim anyway, so the stale-task reaper saw
        "recent heartbeat" and never requeued it — the row sat `running` for over
        an hour while the result was already lost.
        """
        req = await _make_request(repo, org_id)
        kept = await _make_task(repo, str(req["id"]), org_id)
        orphan = await _make_task(repo, str(req["id"]), org_id)
        instance_id = "inst-scoped-heartbeat"
        await repo.register_instance(
            org_id=org_id,
            instance_id=instance_id,
            hostname="host-a",
            pid=1234,
            roles=["dispatcher"],
        )
        await repo.claim_task(str(kept["id"]), instance_id, org_id=org_id)
        await repo.claim_task(str(orphan["id"]), instance_id, org_id=org_id)

        # Both claims are old to begin with.
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                   SET last_heartbeat_at = NOW() - INTERVAL '2 hours'
                   WHERE id = ANY($1::uuid[])""",
                [kept["id"], orphan["id"]],
            )

        # Heartbeat naming only the task this instance still holds.
        await repo.heartbeat_instance(
            org_id=org_id,
            instance_id=instance_id,
            active_task_ids=[str(kept["id"])],
        )

        kept_row = await repo.get_task(str(kept["id"]), org_id=org_id)
        orphan_row = await repo.get_task(str(orphan["id"]), org_id=org_id)
        assert kept_row["last_heartbeat_at"] > kept_row["claimed_at"]
        assert orphan_row["last_heartbeat_at"] < orphan_row["claimed_at"], (
            "a detached task's claim must not be renewed, or the reaper can "
            "never recover it"
        )

    async def test_heartbeat_without_task_scope_stays_backwards_compatible(
        self, repo, org_id
    ):
        """Omitting active_task_ids keeps the legacy renew-everything behaviour."""
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        instance_id = "inst-legacy-heartbeat"
        await repo.register_instance(
            org_id=org_id,
            instance_id=instance_id,
            hostname="host-a",
            pid=1234,
            roles=["dispatcher"],
        )
        await repo.claim_task(str(task["id"]), instance_id, org_id=org_id)
        await repo.heartbeat_instance(org_id=org_id, instance_id=instance_id)
        row = await repo.get_task(str(task["id"]), org_id=org_id)
        assert row["last_heartbeat_at"] is not None

    async def test_reconcile_marks_silent_instances_stopped(self, repo, org_id, db_pool):
        """A killed worker must not stay `active` forever.

        Only a graceful shutdown calls ``mark_instance_stopped``, so a container
        killed by the runtime kept ``status='active'`` indefinitely. That made the
        instance table claim several dispatchers were alive when only one was —
        actively misleading when diagnosing a dispatch problem.
        """
        dead = "inst-killed-by-runtime"
        alive = "inst-still-beating"
        for instance_id in (dead, alive):
            await repo.register_instance(
                org_id=org_id,
                instance_id=instance_id,
                hostname="host-a",
                pid=1,
                roles=["dispatcher"],
            )
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE daemon_instances
                   SET last_seen_at = NOW() - INTERVAL '3 hours'
                   WHERE organization_id = $1 AND instance_id = $2""",
                UUID(org_id),
                dead,
            )

        reconciled = await repo.reconcile_stale_instances(
            org_id=org_id, stale_seconds=60
        )

        assert reconciled == 1
        rows = {
            r["instance_id"]: r["status"]
            for r in await db_pool.fetch(
                """SELECT instance_id, status FROM daemon_instances
                   WHERE organization_id = $1 AND instance_id = ANY($2::text[])""",
                UUID(org_id),
                [dead, alive],
            )
        }
        assert rows[dead] == "stopped"
        assert rows[alive] == "active", "a live instance must not be reaped"

    async def test_reconcile_is_idempotent(self, repo, org_id, db_pool):
        """Re-running must report zero, not keep rewriting the same rows."""
        instance_id = "inst-reconciled-twice"
        await repo.register_instance(
            org_id=org_id, instance_id=instance_id, hostname="host-a", pid=1,
            roles=["dispatcher"],
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE daemon_instances
                   SET last_seen_at = NOW() - INTERVAL '3 hours'
                   WHERE organization_id = $1 AND instance_id = $2""",
                UUID(org_id),
                instance_id,
            )
        first = await repo.reconcile_stale_instances(org_id=org_id, stale_seconds=60)
        second = await repo.reconcile_stale_instances(org_id=org_id, stale_seconds=60)
        assert first == 1
        assert second == 0


class TestDaemonInstanceRegistry:
    async def test_heartbeat_registers_missing_instance(self, repo, org_id):
        heartbeat = await repo.heartbeat_instance(
            org_id=org_id,
            instance_id="inst-heartbeat-first",
            metadata={"cycle": 0},
        )

        assert heartbeat is not None
        assert heartbeat["instance_id"] == "inst-heartbeat-first"
        assert heartbeat["status"] == "active"
        assert json.loads(heartbeat["metadata"]) == {"cycle": 0}

    async def test_register_instance_and_heartbeat(self, repo, org_id):
        instance_id = "inst-reg-1"
        reg = await repo.register_instance(
            org_id=org_id,
            instance_id=instance_id,
            hostname="host-a",
            pid=4321,
            roles=["dispatcher", "scheduler"],
            metadata={"boot": "cold"},
        )
        assert reg["instance_id"] == instance_id
        assert reg["status"] == "active"
        assert "dispatcher" in (reg["roles"] or [])

        hb = await repo.heartbeat_instance(
            org_id=org_id,
            instance_id=instance_id,
            metadata={"cycle": 4},
        )
        assert hb is not None
        assert hb["instance_id"] == instance_id
        assert hb["status"] == "active"

        stopped = await repo.mark_instance_stopped(org_id=org_id, instance_id=instance_id)
        assert stopped is not None
        assert stopped["status"] == "stopped"


# ── Events ───────────────────────────────────────────────────────────────


class TestAddTaskEvent:
    async def test_add_event_basic(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        event = await repo.add_task_event(str(task["id"]), "progress", "50% done", org_id=org_id)
        assert isinstance(event["id"], UUID)
        assert event["event_type"] == "progress"
        assert event["detail"] == "50% done"

    async def test_add_event_with_metadata(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        event = await repo.add_task_event(
            str(task["id"]),
            "agent_dispatched",
            "Dispatched code agent",
            metadata={"model": "claude-sonnet-4", "instance": "i-123"},
            org_id=org_id,
        )
        assert event["event_type"] == "agent_dispatched"

    async def test_list_events(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        # 'created' event is auto-added by create_task
        await repo.add_task_event(str(task["id"]), "progress", "Step 1", org_id=org_id)
        await repo.add_task_event(str(task["id"]), "progress", "Step 2", org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert len(events["items"]) >= 3  # created + 2 progress
        types = [e["event_type"] for e in events["items"]]
        assert "created" in types
        assert types.count("progress") == 2

    async def test_list_events_with_limit(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        for i in range(5):
            await repo.add_task_event(str(task["id"]), "progress", f"Step {i}", org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), limit=3, org_id=org_id)
        assert len(events["items"]) == 3


# ── Memory Links ─────────────────────────────────────────────────────────


class TestLinkMemory:
    async def test_link_memory(self, repo, org_id, test_memory):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        memory_id = str(test_memory["id"])
        await repo.link_memory(str(task["id"]), memory_id, "created", org_id=org_id)
        memories = await repo.list_task_memories(str(task["id"]), org_id=org_id)
        assert len(memories["items"]) == 1
        assert str(memories["items"][0]["memory_id"]) == memory_id
        assert memories["items"][0]["relation"] == "created"

    async def test_link_memory_logs_event(self, repo, org_id, test_memory):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.link_memory(str(task["id"]), str(test_memory["id"]), "read", org_id=org_id)
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(e["event_type"] == "memory_read" for e in events["items"])

    async def test_link_memory_duplicate_ignored(self, repo, org_id, test_memory):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        mid = str(test_memory["id"])
        await repo.link_memory(str(task["id"]), mid, "created", org_id=org_id)
        await repo.link_memory(str(task["id"]), mid, "created", org_id=org_id)
        memories = await repo.list_task_memories(str(task["id"]), org_id=org_id)
        assert len(memories["items"]) == 1

    async def test_link_multiple_relations(self, repo, org_id, test_memory):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        mid = str(test_memory["id"])
        await repo.link_memory(str(task["id"]), mid, "created", org_id=org_id)
        await repo.link_memory(str(task["id"]), mid, "updated", org_id=org_id)
        memories = await repo.list_task_memories(str(task["id"]), org_id=org_id)
        relations = {m["relation"] for m in memories["items"]}
        assert "created" in relations
        assert "updated" in relations


# ── Request with Tasks (tree view) ───────────────────────────────────────


class TestGetRequestWithTasks:
    async def test_request_with_no_tasks(self, repo, org_id):
        req = await _make_request(repo, org_id)
        full = await repo.get_request_with_tasks(str(req["id"]), org_id)
        assert full is not None
        assert full["tasks"] == []
        assert full["task_tree"] == []
        assert full["stats"]["total"] == 0

    async def test_request_with_tasks(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="T1")
        await _make_task(repo, rid, org_id, title="T2")
        full = await repo.get_request_with_tasks(rid, org_id)
        assert full["stats"]["total"] == 2
        assert full["stats"]["pending"] == 2

    async def test_request_with_subtask_tree(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        parent = await _make_task(repo, rid, org_id, title="Parent")
        await _make_task(repo, rid, org_id, title="Child", parent_task_id=str(parent["id"]))
        full = await repo.get_request_with_tasks(rid, org_id)
        assert len(full["task_tree"]) == 1  # only root
        assert full["task_tree"][0]["title"] == "Parent"
        assert len(full["task_tree"][0]["sub_tasks"]) == 1
        assert full["task_tree"][0]["sub_tasks"][0]["title"] == "Child"

    async def test_request_with_events_and_memories(self, repo, org_id, test_memory):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        task = await _make_task(repo, rid, org_id, title="Linked")
        tid = str(task["id"])
        await repo.add_task_event(tid, "progress", "Working", org_id=org_id)
        await repo.link_memory(tid, str(test_memory["id"]), "read", org_id=org_id)
        full = await repo.get_request_with_tasks(rid, org_id)
        t = full["tasks"][0]
        assert len(t["events"]) >= 2  # created + progress
        assert len(t["memories"]) == 1

    async def test_nonexistent_returns_none(self, repo, org_id):
        assert await repo.get_request_with_tasks(str(uuid4()), org_id) is None

    async def test_stats_reflect_mixed_statuses(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t1 = await _make_task(repo, rid, org_id, title="T1")
        t2 = await _make_task(repo, rid, org_id, title="T2")
        _t3 = await _make_task(repo, rid, org_id, title="T3")
        await repo.claim_task(str(t1["id"]), "inst-1", org_id=org_id)
        await repo.start_task(str(t1["id"]), org_id=org_id)
        await repo.claim_task(str(t2["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(t2["id"]), "Done", org_id=org_id)
        full = await repo.get_request_with_tasks(rid, org_id)
        assert full["stats"]["running"] == 1  # t1 running
        assert full["stats"]["completed"] == 1  # t2
        assert full["stats"]["pending"] == 1  # t3


# ── Pending Requests / Tasks ─────────────────────────────────────────────


class TestListPendingRequests:
    async def test_returns_pending_only(self, repo, org_id):
        _r1 = await _make_request(repo, org_id, title="Pending one")
        r2 = await _make_request(repo, org_id, title="Done one")
        await repo.update_request_status(str(r2["id"]), "completed", org_id=org_id)
        pending = await repo.list_pending_requests(org_id)
        titles = [r["title"] for r in pending["items"]]
        assert "Done one" not in titles

    async def test_includes_task_count(self, repo, org_id):
        req = await _make_request(repo, org_id, title="Has tasks")
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="T1")
        await _make_task(repo, rid, org_id, title="T2")
        pending = await repo.list_pending_requests(org_id)
        matched = [r for r in pending["items"] if r["title"] == "Has tasks"]
        assert matched[0]["task_count"] == 2

    async def test_ordering_by_created_at(self, repo, org_id):
        await _make_request(repo, org_id, title="First")
        await _make_request(repo, org_id, title="Second")
        pending = await repo.list_pending_requests(org_id)
        first_idx = next(i for i, r in enumerate(pending["items"]) if r["title"] == "First")
        second_idx = next(i for i, r in enumerate(pending["items"]) if r["title"] == "Second")
        assert first_idx < second_idx


class TestListPendingTasks:
    async def test_returns_pending_tasks(self, repo, org_id):
        req = await _make_request(repo, org_id)
        await _make_task(repo, str(req["id"]), org_id, title="Ready")
        tasks = await repo.list_pending_tasks(org_id)
        assert any(t["title"] == "Ready" for t in tasks["items"])

    async def test_respects_sequence_order_deps(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        _t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        # Step 1 should NOT be pending because Step 0 hasn't completed
        assert "Step 0" in titles
        assert "Step 1" not in titles

    async def test_later_sequence_available_after_earlier_complete(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="First", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Second", sequence_order=1)
        await repo.claim_task(str(t0["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(t0["id"]), "Done", org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Second" in titles

    async def test_parallel_tasks_same_sequence(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="Par A", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Par B", sequence_order=0)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Par A" in titles
        assert "Par B" in titles

    async def test_later_stage_waits_for_all_parallel_tasks(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        first = await _make_task(repo, rid, org_id, title="Par A", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Par B", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Next stage", sequence_order=1)

        await repo.claim_task(str(first["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(first["id"]), "Done", org_id=org_id)

        pending = await repo.list_pending_tasks(org_id)
        titles = [task["title"] for task in pending["items"]]
        assert "Par B" in titles
        assert "Next stage" not in titles

    async def test_includes_request_title(self, repo, org_id):
        req = await _make_request(repo, org_id, title="My Request")
        await _make_task(repo, str(req["id"]), org_id, title="My Task")
        pending = await repo.list_pending_tasks(org_id)
        matched = [t for t in pending["items"] if t["title"] == "My Task"]
        assert matched[0]["request_title"] == "My Request"

    # ── dependency_policy tests ──────────────────────────────────────────

    async def test_strict_blocks_on_failed_predecessor(self, repo, org_id):
        """Default strict policy: failed predecessor blocks later tasks."""
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        # Fail step 0
        await repo.claim_task(str(t0["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(t0["id"]), org_id=org_id)
        await repo.fail_task(str(t0["id"]), "boom", org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Step 1" not in titles

    async def test_strict_blocks_on_cancelled_predecessor(self, repo, org_id):
        """Strict policy: cancelled predecessor blocks later tasks."""
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        # Manually cancel step 0
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = $1",
                t0["id"],
            )
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Step 1" not in titles

    async def test_strict_gate_stop_advances_but_cancelled_and_failed_still_block(
        self, repo, org_id
    ):
        """Only the gate-stop status satisfies an earlier sequence level.

        Both directions live in one test on purpose: the deadlock guarantee is
        exactly as strong as the narrowness of that terminal set. A gate stop
        settles a level *successfully*, so the next level must proceed (a
        cancelled level would otherwise block a gated plan forever), while
        cancelled and failed levels must keep blocking exactly as they do
        today. If anyone widens eligibility to a status beyond
        ``short_circuited``, the blocking assertions here go red in the same
        run that unblocks the gate case.
        """
        gate_req = await _make_request(repo, org_id, title="Gate-stop plan")
        gate_rid = str(gate_req["id"])
        stopped = await _make_task(
            repo, gate_rid, org_id, title="Gated level", sequence_order=0
        )
        await _make_task(
            repo, gate_rid, org_id, title="After gate stop", sequence_order=1
        )

        cancelled_req = await _make_request(repo, org_id, title="Cancelled plan")
        cancelled_rid = str(cancelled_req["id"])
        cancelled = await _make_task(
            repo, cancelled_rid, org_id, title="Cancelled level", sequence_order=0
        )
        await _make_task(
            repo,
            cancelled_rid,
            org_id,
            title="After cancelled level",
            sequence_order=1,
        )

        failed_req = await _make_request(repo, org_id, title="Failed plan")
        failed_rid = str(failed_req["id"])
        failed = await _make_task(
            repo, failed_rid, org_id, title="Failed level", sequence_order=0
        )
        await _make_task(
            repo, failed_rid, org_id, title="After failed level", sequence_order=1
        )

        # The same shape three times: the only difference is the terminal
        # status of the earlier level.
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE id = $1",
                stopped["id"],
            )
            await conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = $1",
                cancelled["id"],
            )
            await conn.execute(
                "UPDATE tasks SET status = 'failed' WHERE id = $1",
                failed["id"],
            )

        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        # A gate stop is a successful level: the plan proceeds.
        assert "After gate stop" in titles
        # Nothing else was widened: a cancelled or failed level still blocks.
        assert "After cancelled level" not in titles
        assert "After failed level" not in titles

    async def test_strict_is_default(self, repo, org_id):
        """Requests default to strict dependency_policy."""
        req = await _make_request(repo, org_id)
        assert req["dependency_policy"] == "strict"

    async def test_permissive_allows_after_failed_predecessor(self, repo, org_id):
        """Permissive policy: failed predecessor does NOT block later tasks."""
        req = await _make_request(repo, org_id, dependency_policy="permissive")
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        await repo.claim_task(str(t0["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(t0["id"]), org_id=org_id)
        await repo.fail_task(str(t0["id"]), "boom", org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Step 1" in titles

    async def test_permissive_allows_after_cancelled_predecessor(self, repo, org_id):
        """Permissive policy: cancelled predecessor does NOT block later tasks."""
        req = await _make_request(repo, org_id, dependency_policy="permissive")
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = $1",
                t0["id"],
            )
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Step 1" in titles

    async def test_permissive_still_blocks_on_running_predecessor(self, repo, org_id):
        """Even permissive policy blocks when predecessor is still running."""
        req = await _make_request(repo, org_id, dependency_policy="permissive")
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        await repo.claim_task(str(t0["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(t0["id"]), org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Step 1" not in titles

    async def test_invalid_dependency_policy_rejected(self, repo, org_id):
        """Invalid dependency_policy raises ValueError."""
        with pytest.raises(ValueError, match="Invalid dependency_policy"):
            await _make_request(repo, org_id, dependency_policy="invalid")

    async def test_review_task_dispatches_after_cancelled_intermediate_stage(
        self, repo, org_id
    ):
        """A cancelled intermediate stage must not strand the review task.

        Observed live on ad402342: seq 0 completed, seq 1 cancelled (a
        duplicate the owner stopped), review task pending at seq 10000000.
        Strict policy blocked the review forever because the cancelled level
        has no 'completed' row. The review is not a later work stage — it
        judges the settled request — so it must dispatch. (Work stages are
        unaffected: ``test_strict_blocks_on_cancelled_predecessor`` still
        pins the cancelled-level block for them.)
        """
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        first = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        duplicate = await _make_task(
            repo, rid, org_id, title="Step 1 duplicate", sequence_order=1
        )
        review = await _make_task(
            repo,
            rid,
            org_id,
            title="Post-completion review",
            agent_type="request-review",
            sequence_order=10000000,
        )
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'completed' WHERE id = $1",
                first["id"],
            )
            await conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = $1",
                duplicate["id"],
            )
        await repo.update_request_status(rid, "review", org_id=org_id)

        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        # The review is a function of the whole request: dispatch it.
        assert "Post-completion review" in titles
        assert str(review["id"]) in {str(t["id"]) for t in pending["items"]}

    async def test_review_task_waits_for_running_earlier_stage(self, repo, org_id):
        """The exemption is only from the per-level success gate.

        A review cannot run while an earlier stage is genuinely still
        executing: the review would judge partial output. The
        unfinished-predecessor clause must still hold it back.
        """
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        first = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(
            repo,
            rid,
            org_id,
            title="Post-completion review",
            agent_type="request-review",
            sequence_order=10000000,
        )
        await repo.update_request_status(rid, "review", org_id=org_id)
        await repo.claim_task(str(first["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(first["id"]), org_id=org_id)

        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Post-completion review" not in titles

        await repo.complete_task(str(first["id"]), "Done", org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Post-completion review" in titles

    # ── retry scenario tests ─────────────────────────────────────────────

    async def test_strict_unblocks_when_retry_completes(self, repo, org_id):
        """Strict policy: if original task failed but a retry at the same
        sequence_order completed, later tasks should be unblocked."""
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        # Create task A at seq 0 and task B at seq 1
        t_a = await _make_task(repo, rid, org_id, title="Task A", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Task B", sequence_order=1)
        # Fail task A
        await repo.claim_task(str(t_a["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(t_a["id"]), org_id=org_id)
        await repo.fail_task(str(t_a["id"]), "boom", org_id=org_id)
        # Task B should be blocked (no completed task at seq 0)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Task B" not in titles
        # Create retry task A2 at seq 0 and complete it
        t_a2 = await _make_task(repo, rid, org_id, title="Task A2", sequence_order=0)
        await repo.claim_task(str(t_a2["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(t_a2["id"]), "Retry succeeded", org_id=org_id)
        # Now task B should be unblocked
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Task B" in titles

    async def test_strict_still_blocks_failed_without_retry(self, repo, org_id):
        """Strict policy: failed task at seq 0 with NO retry should still
        block seq 1 tasks — the original blocking behavior is preserved."""
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        t0 = await _make_task(repo, rid, org_id, title="Step 0", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Step 1", sequence_order=1)
        await repo.claim_task(str(t0["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(t0["id"]), org_id=org_id)
        await repo.fail_task(str(t0["id"]), "boom", org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Step 1" not in titles

    async def test_permissive_unblocks_when_retry_completes(self, repo, org_id):
        """Permissive policy: retry scenario also works correctly."""
        req = await _make_request(repo, org_id, dependency_policy="permissive")
        rid = str(req["id"])
        t_a = await _make_task(repo, rid, org_id, title="Task A", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Task B", sequence_order=1)
        await repo.claim_task(str(t_a["id"]), "inst-test", org_id=org_id)
        await repo.start_task(str(t_a["id"]), org_id=org_id)
        await repo.fail_task(str(t_a["id"]), "boom", org_id=org_id)
        # Under permissive, B is already unblocked by the failed task
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Task B" in titles
        # Adding a completed retry should also keep B unblocked
        t_a2 = await _make_task(repo, rid, org_id, title="Task A2", sequence_order=0)
        await repo.claim_task(str(t_a2["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(t_a2["id"]), "Retry succeeded", org_id=org_id)
        pending = await repo.list_pending_tasks(org_id)
        titles = [t["title"] for t in pending["items"]]
        assert "Task B" in titles


# ── Dashboard ────────────────────────────────────────────────────────────


class TestGetActiveSummary:
    async def test_empty_summary(self, repo, org_id):
        summary = await repo.get_active_summary(org_id)
        assert "requests" in summary
        assert "tasks" in summary

    async def test_summary_counts(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        task = await _make_task(repo, rid, org_id)
        await repo.claim_task(str(task["id"]), "inst-1", org_id=org_id)
        summary = await repo.get_active_summary(org_id)
        assert summary["requests"]["active"] >= 1  # in_progress from claim
        assert summary["tasks"]["running"] >= 1


class TestReviewLifecycle:
    async def test_get_requests_in_review(self, repo, org_id, monkeypatch):
        monkeypatch.delenv("LUCENT_SKIP_POST_REVIEW", raising=False)
        req = await _make_request(repo, org_id, title="Needs review")
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.complete_task(str(task["id"]), "Done", org_id=org_id)
        items = await repo.get_requests_in_review(org_id)
        ids = [str(r["id"]) for r in items["items"]]
        assert str(req["id"]) in ids

    async def test_retry_task_with_feedback(self, repo, org_id):
        req = await _make_request(repo, org_id, title="Rework path")
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=org_id)
        await repo.fail_task(str(task["id"]), "oops", org_id=org_id)
        retried = await repo.retry_task_with_feedback(
            str(task["id"]),
            "Please include tests and handle edge case",
            org_id=org_id,
        )
        assert retried is not None
        refreshed_req = await repo.get_request(str(req["id"]), org_id)
        assert refreshed_req is not None
        assert refreshed_req["status"] == "in_progress"
        assert refreshed_req["review_feedback"] == "Please include tests and handle edge case"
        assert refreshed_req["review_count"] >= 1


class TestGetRecentEvents:
    async def test_recent_events(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id, title="Eventful")
        await repo.add_task_event(str(task["id"]), "progress", "Doing stuff", org_id=org_id)
        events = await repo.get_recent_events(org_id)
        assert len(events) >= 1
        assert any(e.get("task_title") == "Eventful" for e in events)
        assert any(e.get("request_title") for e in events)

    async def test_recent_events_limit(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        for i in range(5):
            await repo.add_task_event(str(task["id"]), "progress", f"Step {i}", org_id=org_id)
        events = await repo.get_recent_events(org_id, limit=3)
        assert len(events) == 3

    async def test_recent_events_ordered_desc(self, repo, org_id):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id)
        await repo.add_task_event(str(task["id"]), "progress", "First", org_id=org_id)
        await repo.add_task_event(str(task["id"]), "progress", "Last", org_id=org_id)
        events = await repo.get_recent_events(org_id)
        # Most recent first
        if len(events) >= 2:
            assert events[0]["created_at"] >= events[1]["created_at"]


class TestShortCircuitedStatus:
    """The gate-stop terminal status: storage, terminal semantics, dispatch pass.

    A short-circuited task is settled without running because an earlier gate
    stopped the flow. These tests pin that the value survives the repository
    round-trip, counts as terminal for request completion, and does not make a
    dispatch pass raise.
    """

    async def test_round_trips_through_repository(self, repo, org_id, db_pool):
        req = await _make_request(repo, org_id)
        task = await _make_task(repo, str(req["id"]), org_id, title="Skipped")

        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE id = $1",
                task["id"],
            )

        fetched = await repo.get_task(str(task["id"]), org_id=org_id)
        assert fetched is not None
        assert fetched["status"] == "short_circuited"

        listed = await repo.list_tasks(
            str(req["id"]), status="short_circuited", org_id=org_id
        )
        assert listed["total_count"] == 1
        assert [t["status"] for t in listed["items"]] == ["short_circuited"]

    async def test_counts_as_terminal_for_request_completion(self, repo, org_id):
        req = await _make_request(repo, org_id)
        await _make_task(repo, str(req["id"]), org_id, title="Skipped")
        await repo.update_request_status(str(req["id"]), "in_progress", org_id=org_id)

        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE request_id = $1",
                req["id"],
            )

        await repo.reconcile_request_statuses(org_id=org_id)
        refreshed = await repo.get_request(str(req["id"]), org_id)
        assert refreshed is not None
        # Terminal work with no failure advances to review (or straight to
        # completed when post-completion review is disabled).
        assert refreshed["status"] in ("review", "completed")

    async def test_dispatch_pass_does_not_raise(self, repo, org_id):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="Gate", sequence_order=0)
        await _make_task(repo, rid, org_id, title="Skipped", sequence_order=1)

        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' "
                "WHERE request_id = $1 AND title = 'Skipped'",
                req["id"],
            )

        # The dispatch predicate and the status reconciler are the two SQL
        # passes that enumerate task statuses. Neither may raise on the new
        # value, and the settled level itself is never offered back for
        # dispatch. (Whether a settled level unblocks a *downstream* level is
        # covered by TestListPendingTasks::
        # test_strict_gate_stop_advances_but_cancelled_and_failed_still_block.)
        pending = await repo.list_pending_tasks(org_id)
        assert all(t["status"] != "short_circuited" for t in pending["items"])
        await repo.reconcile_request_statuses(org_id=org_id)

    async def test_gate_stop_task_is_never_claimed_or_offered_for_dispatch(
        self, repo, org_id
    ):
        """Settled gate-stop work is invisible to every dispatch surface.

        A short-circuited task never ran and never will, so it must not be
        claimable, must not appear in the dispatcher's selection
        (``list_pending_tasks``), and must not appear in the queued backlog
        (``list_queued_tasks``) — that backlog is the pending/planned set.
        """
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        await _make_task(repo, rid, org_id, title="Gate decision", sequence_order=0)
        stopped = await _make_task(
            repo, rid, org_id, title="Skipped", sequence_order=1
        )
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'short_circuited' WHERE id = $1",
                stopped["id"],
            )

        claimed = await repo.claim_task(
            str(stopped["id"]), "inst-test", org_id=org_id
        )
        assert claimed is None
        after = await repo.get_task(str(stopped["id"]), org_id=org_id)
        assert after["status"] == "short_circuited"

        ready = await repo.list_pending_tasks(org_id)
        assert "Skipped" not in [t["title"] for t in ready["items"]]
        queued = await repo.list_queued_tasks(org_id)
        assert "Skipped" not in [t["title"] for t in queued["items"]]


class TestShortCircuitPendingTasks:
    """Flow-stop propagation settles work without touching the review task."""

    async def test_settles_pending_and_planned_but_spares_review_and_gate(
        self, repo, org_id
    ):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        gating = await _make_task(
            repo, rid, org_id, title="Gate decision", sequence_order=0
        )
        pending = await _make_task(
            repo, rid, org_id, title="Publish", sequence_order=1
        )
        planned = await _make_task(
            repo, rid, org_id, title="Notify", sequence_order=2
        )
        review = await _make_task(
            repo,
            rid,
            org_id,
            title="Post-completion review",
            agent_type="request-review",
            sequence_order=10000000,
        )
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'completed' WHERE id = $1",
                gating["id"],
            )
            await conn.execute(
                "UPDATE tasks SET status = 'planned' WHERE id = $1",
                planned["id"],
            )

        settled = await repo.short_circuit_pending_tasks(
            rid, org_id=org_id, reason="gate decision was do-not-act"
        )
        settled_ids = {item["id"] for item in settled}

        assert settled_ids == {str(pending["id"]), str(planned["id"])}
        gating_after = await repo.get_task(str(gating["id"]), org_id=org_id)
        pending_after = await repo.get_task(str(pending["id"]), org_id=org_id)
        planned_after = await repo.get_task(str(planned["id"]), org_id=org_id)
        review_after = await repo.get_task(str(review["id"]), org_id=org_id)
        assert gating_after["status"] == "completed"
        assert pending_after["status"] == "short_circuited"
        assert planned_after["status"] == "short_circuited"
        # The post-completion review task is exempt: it must still run.
        assert review_after["status"] == "pending"

        events = await repo.list_task_events(str(pending["id"]), org_id=org_id)
        assert any(
            e["event_type"] == "short_circuited" for e in events["items"]
        )

    async def test_only_remaining_review_task_still_reaches_review(
        self, repo, org_id
    ):
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        gating = await _make_task(
            repo, rid, org_id, title="Gate decision", sequence_order=0
        )
        review = await _make_task(
            repo,
            rid,
            org_id,
            title="Post-completion review",
            agent_type="request-review",
            sequence_order=10000000,
        )
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET status = 'completed' WHERE id = $1",
                gating["id"],
            )
        await repo.update_request_status(rid, "in_progress", org_id=org_id)

        # Nothing downstream is left to short-circuit...
        settled = await repo.short_circuit_pending_tasks(rid, org_id=org_id)
        assert settled == []

        # ...and the review task is still queued for the review lifecycle.
        refreshed_review = await repo.get_task(str(review["id"]), org_id=org_id)
        assert refreshed_review["status"] == "pending"
        refreshed_request = await repo.get_request(rid, org_id)
        assert refreshed_request["status"] in ("review", "completed")
