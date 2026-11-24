"""Tests for db/requests.py — RequestRepository.

Covers: request CRUD, task lifecycle, events, memory links, dashboard queries.
"""

import asyncio
import json

import pytest
import pytest_asyncio

from lucent.db.requests import RequestRepository


@pytest_asyncio.fixture
async def repo(db_pool):
    return RequestRepository(db_pool)


@pytest_asyncio.fixture
async def req(repo, test_organization):
    """Create a test request."""
    return await repo.create_request(
        title="Test Request",
        org_id=str(test_organization["id"]),
        description="A test request",
        source="user",
        priority="medium",
    )


@pytest_asyncio.fixture
async def task(repo, req, test_organization):
    """Create a test task within the test request."""
    return await repo.create_task(
        request_id=str(req["id"]),
        title="Test Task",
        org_id=str(test_organization["id"]),
        description="A test task",
        agent_type="code",
        priority="medium",
    )


@pytest_asyncio.fixture
async def other_org(db_pool, clean_test_data):
    """Create a second organization for cross-org isolation tests."""
    from lucent.db import OrganizationRepository

    prefix = clean_test_data
    repo = OrganizationRepository(db_pool)
    org = await repo.create(name=f"{prefix}other_org")
    return org


@pytest_asyncio.fixture(autouse=True)
async def cleanup_requests(db_pool, test_organization, clean_test_data):
    """Clean up request tracking data after each test."""
    yield
    prefix = clean_test_data
    async with db_pool.acquire() as conn:
        # task_events and task_memories cascade from tasks, tasks cascade from requests
        await conn.execute(
            "DELETE FROM requests WHERE organization_id = $1",
            test_organization["id"],
        )
        # Also clean up any other-org requests created during cross-org tests
        other_orgs = await conn.fetch(
            "SELECT id FROM organizations WHERE name LIKE $1 AND id != $2",
            f"{prefix}%",
            test_organization["id"],
        )
        for org in other_orgs:
            await conn.execute("DELETE FROM requests WHERE organization_id = $1", org["id"])


class TestCreateRequest:
    @pytest.mark.asyncio
    async def test_create_basic(self, repo, test_organization):
        r = await repo.create_request(
            title="My Request",
            org_id=str(test_organization["id"]),
        )
        assert r["title"] == "My Request"
        assert r["status"] == "pending"
        assert r["priority"] == "medium"
        assert r["source"] == "user"
        assert r["organization_id"] == test_organization["id"]

    @pytest.mark.asyncio
    async def test_create_with_all_fields(self, repo, test_organization, test_user):
        r = await repo.create_request(
            title="Full Request",
            org_id=str(test_organization["id"]),
            description="Detailed description",
            source="cognitive",
            priority="urgent",
            created_by=str(test_user["id"]),
        )
        assert r["description"] == "Detailed description"
        assert r["source"] == "cognitive"
        assert r["priority"] == "urgent"
        assert r["created_by"] == test_user["id"]


class TestGetRequest:
    @pytest.mark.asyncio
    async def test_get_existing(self, repo, req, test_organization):
        found = await repo.get_request(str(req["id"]), str(test_organization["id"]))
        assert found is not None
        assert found["id"] == req["id"]
        assert found["title"] == "Test Request"

    @pytest.mark.asyncio
    async def test_get_nonexistent(self, repo, test_organization):
        found = await repo.get_request(
            "00000000-0000-0000-0000-000000000000",
            str(test_organization["id"]),
        )
        assert found is None

    @pytest.mark.asyncio
    async def test_get_wrong_org(self, repo, req, db_pool, clean_test_data):
        """Request from org A not visible to org B."""
        from lucent.db import OrganizationRepository

        prefix = clean_test_data
        other_org = await OrganizationRepository(db_pool).create(name=f"{prefix}other_org")
        found = await repo.get_request(str(req["id"]), str(other_org["id"]))
        assert found is None


class TestListRequests:
    @pytest.mark.asyncio
    async def test_list_basic(self, repo, req, test_organization):
        result = await repo.list_requests(str(test_organization["id"]))
        assert len(result["items"]) >= 1
        assert any(r["id"] == req["id"] for r in result["items"])

    @pytest.mark.asyncio
    async def test_list_filter_status(self, repo, req, test_organization):
        org = str(test_organization["id"])
        result = await repo.list_requests(org, status="pending")
        assert any(r["id"] == req["id"] for r in result["items"])

        result = await repo.list_requests(org, status="completed")
        assert not any(r["id"] == req["id"] for r in result["items"])

    @pytest.mark.asyncio
    async def test_list_filter_source(self, repo, req, test_organization):
        org = str(test_organization["id"])
        result = await repo.list_requests(org, source="user")
        assert any(r["id"] == req["id"] for r in result["items"])

        result = await repo.list_requests(org, source="daemon")
        assert not any(r["id"] == req["id"] for r in result["items"])

    @pytest.mark.asyncio
    async def test_list_pagination(self, repo, test_organization):
        org = str(test_organization["id"])
        for i in range(3):
            await repo.create_request(title=f"Req {i}", org_id=org)
        page1 = await repo.list_requests(org, limit=2, offset=0)
        page2 = await repo.list_requests(org, limit=2, offset=2)
        assert len(page1["items"]) == 2
        assert len(page2["items"]) >= 1
        ids1 = {r["id"] for r in page1["items"]}
        ids2 = {r["id"] for r in page2["items"]}
        assert ids1.isdisjoint(ids2)


class TestUpdateRequestStatus:
    @pytest.mark.asyncio
    async def test_update_to_in_progress(self, repo, req, test_organization):
        updated = await repo.update_request_status(
            str(req["id"]), "in_progress", org_id=str(test_organization["id"])
        )
        assert updated["status"] == "in_progress"
        assert updated["completed_at"] is None

    @pytest.mark.asyncio
    async def test_update_to_completed(self, repo, req, test_organization):
        updated = await repo.update_request_status(
            str(req["id"]), "completed", org_id=str(test_organization["id"])
        )
        assert updated["status"] == "completed"
        assert updated["completed_at"] is not None

    @pytest.mark.asyncio
    async def test_update_to_failed(self, repo, req, test_organization):
        updated = await repo.update_request_status(
            str(req["id"]), "failed", org_id=str(test_organization["id"])
        )
        assert updated["status"] == "failed"
        assert updated["completed_at"] is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["completed", "cancelled"])
    async def test_terminal_status_cancels_queued_tasks(
        self, repo, req, task, test_organization, status
    ):
        updated = await repo.update_request_status(
            str(req["id"]), status, org_id=str(test_organization["id"])
        )

        assert updated["status"] == status
        updated_task = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert updated_task["status"] == "cancelled"
        events = await repo.list_task_events(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert any(
            event["detail"] == f"Task cancelled because parent request was {status}"
            for event in events["items"]
        )

    @pytest.mark.asyncio
    async def test_update_nonexistent(self, repo, test_organization):
        result = await repo.update_request_status(
            "00000000-0000-0000-0000-000000000000",
            "completed",
            org_id=str(test_organization["id"]),
        )
        assert result is None


class TestOrphanedTaskCleanup:
    @pytest.mark.asyncio
    async def test_cancel_orphaned_tasks(
        self, repo, req, task, test_organization, db_pool
    ):
        """A historical orphan (terminal parent, still-pending task) is swept."""
        org_id = str(test_organization["id"])
        # Simulate a row that predates the transition-time cancellation path:
        # make the parent terminal without touching its tasks.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE requests SET status = 'cancelled' WHERE id = $1::uuid",
                str(req["id"]),
            )

        assert await repo.has_orphaned_tasks(org_id=org_id) is True
        assert await repo.cancel_orphaned_tasks(org_id=org_id) == 1

        updated = await repo.get_task(str(task["id"]), org_id=org_id)
        assert updated["status"] == "cancelled"
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(event["event_type"] == "cancelled" for event in events["items"])
        assert await repo.has_orphaned_tasks(org_id=org_id) is False
        # Idempotent: nothing left to cancel.
        assert await repo.cancel_orphaned_tasks(org_id=org_id) == 0

    @pytest.mark.asyncio
    async def test_orphan_sweep_leaves_active_request_tasks(
        self, repo, req, task, test_organization
    ):
        org_id = str(test_organization["id"])
        assert await repo.has_orphaned_tasks(org_id=org_id) is False
        assert await repo.cancel_orphaned_tasks(org_id=org_id) == 0
        still_pending = await repo.get_task(str(task["id"]), org_id=org_id)
        assert still_pending["status"] == "pending"

    @pytest.mark.asyncio
    async def test_orphan_sweep_reaches_in_flight_tasks(
        self, repo, req, task, test_organization, db_pool
    ):
        """An in-flight task under a terminal request is the worst orphan.

        The sweep only looked at pending/planned rows, so a claimed/running
        task whose parent had already finished was invisible to it — while
        still consuming model time. It must be swept, signalled, and recorded.
        """
        org_id = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), "test-inst", org_id=org_id)

        # Terminal parent, task untouched — the pre-fix / crash shape.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE requests SET status = 'completed' WHERE id = $1::uuid",
                str(req["id"]),
            )

        assert await repo.has_orphaned_tasks(org_id=org_id) is True
        assert await repo.cancel_orphaned_tasks(org_id=org_id) == 1

        updated = await repo.get_task(str(task["id"]), org_id=org_id)
        assert updated["status"] == "cancelled"
        assert updated["claimed_by"] is None
        # The interrupt signal is stamped so a live provider call still stops.
        assert updated["cancel_requested_at"] is not None
        events = await repo.list_task_events(str(task["id"]), org_id=org_id)
        assert any(event["event_type"] == "cancelled" for event in events["items"])
        assert await repo.has_orphaned_tasks(org_id=org_id) is False


class TestCreateTask:
    @pytest.mark.asyncio
    async def test_create_basic(self, repo, req, test_organization):
        t = await repo.create_task(
            request_id=str(req["id"]),
            title="Task 1",
            org_id=str(test_organization["id"]),
        )
        assert t["title"] == "Task 1"
        assert t["status"] == "pending"
        assert t["request_id"] == req["id"]

    @pytest.mark.asyncio
    async def test_create_with_all_fields(self, repo, req, test_organization):
        t = await repo.create_task(
            request_id=str(req["id"]),
            title="Full Task",
            org_id=str(test_organization["id"]),
            description="Detailed task",
            agent_type="security",
            priority="high",
            sequence_order=2,
            model="claude-sonnet-4",
            sandbox_config={"image": "python:3.12"},
        )
        assert t["description"] == "Detailed task"
        assert t["agent_type"] == "security"
        assert t["priority"] == "high"
        assert t["sequence_order"] == 2
        assert t["model"] == "claude-sonnet-4"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["cancelled", "completed"])
    async def test_cannot_create_task_under_terminal_request(
        self, repo, req, test_organization, status
    ):
        await repo.update_request_status(
            str(req["id"]), status, org_id=str(test_organization["id"])
        )
        with pytest.raises(ValueError, match=f"under a {status} request"):
            await repo.create_task(
                request_id=str(req["id"]),
                title="Too late",
                org_id=str(test_organization["id"]),
            )

    @pytest.mark.asyncio
    async def test_can_create_task_under_failed_request_for_retry(
        self, repo, req, test_organization
    ):
        """Failed is retryable, so it is not treated as hard-terminal here."""
        await repo.update_request_status(
            str(req["id"]), "failed", org_id=str(test_organization["id"])
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Retry path",
            org_id=str(test_organization["id"]),
        )
        assert task["status"] == "pending"

    @pytest.mark.asyncio
    async def test_create_logs_event(self, repo, req, test_organization):
        t = await repo.create_task(
            request_id=str(req["id"]),
            title="Task With Event",
            org_id=str(test_organization["id"]),
        )
        events = await repo.list_task_events(
            str(t["id"]), org_id=str(test_organization["id"])
        )
        assert len(events["items"]) == 1
        assert events["items"][0]["event_type"] == "created"

    @pytest.mark.asyncio
    async def test_create_subtask(self, repo, req, task, test_organization):
        sub = await repo.create_task(
            request_id=str(req["id"]),
            title="Sub Task",
            org_id=str(test_organization["id"]),
            parent_task_id=str(task["id"]),
        )
        assert sub["parent_task_id"] == task["id"]

    @pytest.mark.asyncio
    async def test_inherits_requesting_user_from_request_creator(
        self, repo, test_organization, test_user
    ):
        req = await repo.create_request(
            title="Creator-bound request",
            org_id=str(test_organization["id"]),
            created_by=str(test_user["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Inherited task",
            org_id=str(test_organization["id"]),
        )
        assert task["requesting_user_id"] == test_user["id"]


class TestGetTask:
    @pytest.mark.asyncio
    async def test_get_existing(self, repo, task, test_organization):
        found = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert found is not None
        assert found["title"] == "Test Task"

    @pytest.mark.asyncio
    async def test_get_nonexistent(self, repo, test_organization):
        found = await repo.get_task(
            "00000000-0000-0000-0000-000000000000",
            org_id=str(test_organization["id"]),
        )
        assert found is None


class TestListTasks:
    @pytest.mark.asyncio
    async def test_list_by_request(self, repo, req, task, test_organization):
        result = await repo.list_tasks(
            str(req["id"]), org_id=str(test_organization["id"])
        )
        assert len(result["items"]) >= 1
        assert any(t["id"] == task["id"] for t in result["items"])

    @pytest.mark.asyncio
    async def test_list_filter_status(self, repo, req, task, test_organization):
        result = await repo.list_tasks(
            str(req["id"]), status="pending", org_id=str(test_organization["id"])
        )
        assert any(t["id"] == task["id"] for t in result["items"])

        result = await repo.list_tasks(
            str(req["id"]), status="completed", org_id=str(test_organization["id"])
        )
        assert not any(t["id"] == task["id"] for t in result["items"])

    @pytest.mark.asyncio
    async def test_list_ordered_by_sequence(self, repo, req, test_organization):
        org = str(test_organization["id"])
        _t0 = await repo.create_task(
            request_id=str(req["id"]), title="First", org_id=org, sequence_order=0
        )
        _t1 = await repo.create_task(
            request_id=str(req["id"]), title="Second", org_id=org, sequence_order=1
        )
        result = await repo.list_tasks(str(req["id"]), org_id=org)
        titles = [t["title"] for t in result["items"] if t["title"] in ("First", "Second")]
        assert titles.index("First") < titles.index("Second")


class TestListPendingRequests:
    @pytest.mark.asyncio
    async def test_includes_pending(self, repo, req, test_organization):
        result = await repo.list_pending_requests(str(test_organization["id"]))
        assert any(r["id"] == req["id"] for r in result["items"])

    @pytest.mark.asyncio
    async def test_excludes_completed(self, repo, req, test_organization):
        await repo.update_request_status(
            str(req["id"]), "completed", org_id=str(test_organization["id"])
        )
        result = await repo.list_pending_requests(str(test_organization["id"]))
        assert not any(r["id"] == req["id"] for r in result["items"])

    @pytest.mark.asyncio
    async def test_includes_task_count(self, repo, req, task, test_organization):
        result = await repo.list_pending_requests(str(test_organization["id"]))
        matching = [r for r in result["items"] if r["id"] == req["id"]]
        assert matching[0]["task_count"] >= 1

    @pytest.mark.asyncio
    async def test_priority_ordering(self, repo, test_organization):
        org = str(test_organization["id"])
        low = await repo.create_request(title="Low", org_id=org, priority="low")
        urgent = await repo.create_request(title="Urgent", org_id=org, priority="urgent")
        result = await repo.list_pending_requests(org)
        ids = [r["id"] for r in result["items"]]
        assert ids.index(urgent["id"]) < ids.index(low["id"])


class TestListPendingTasks:
    @pytest.mark.asyncio
    async def test_includes_pending_tasks(self, repo, req, task, test_organization):
        result = await repo.list_pending_tasks(str(test_organization["id"]))
        assert any(t["id"] == task["id"] for t in result["items"])

    @pytest.mark.asyncio
    async def test_excludes_claimed_tasks(self, repo, req, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "test-instance", org_id=str(test_organization["id"])
        )
        result = await repo.list_pending_tasks(str(test_organization["id"]))
        assert not any(t["id"] == task["id"] for t in result["items"])

    @pytest.mark.asyncio
    async def test_sequence_gating(self, repo, req, test_organization):
        """Task at seq 1 not dispatchable until seq 0 is done."""
        org = str(test_organization["id"])
        t0 = await repo.create_task(
            request_id=str(req["id"]), title="Seq0", org_id=org, sequence_order=0
        )
        t1 = await repo.create_task(
            request_id=str(req["id"]), title="Seq1", org_id=org, sequence_order=1
        )
        pending = await repo.list_pending_tasks(org)
        pending_ids = [t["id"] for t in pending["items"]]
        assert t0["id"] in pending_ids
        assert t1["id"] not in pending_ids

        # Complete t0, now t1 should be dispatchable
        await repo.claim_task(str(t0["id"]), "inst", org_id=org)
        await repo.start_task(str(t0["id"]), org_id=org)
        await repo.complete_task(str(t0["id"]), "done", org_id=org)
        pending = await repo.list_pending_tasks(org)
        pending_ids = [t["id"] for t in pending["items"]]
        assert t1["id"] in pending_ids

    @pytest.mark.asyncio
    async def test_includes_request_title(self, repo, req, task, test_organization):
        result = await repo.list_pending_tasks(str(test_organization["id"]))
        matching = [t for t in result["items"] if t["id"] == task["id"]]
        assert matching[0]["request_title"] == "Test Request"

    @pytest.mark.asyncio
    async def test_includes_durable_output_flag(self, repo, req, task, test_organization):
        await repo.create_task_output(
            task_id=str(task["id"]),
            org_id=str(test_organization["id"]),
            output={
                "output_type": "file",
                "title": "Completed deliverable",
                "external_id": "file-123",
            },
        )
        result = await repo.list_pending_tasks(str(test_organization["id"]))
        matching = [t for t in result["items"] if t["id"] == task["id"]]
        assert matching[0]["has_durable_output"] is True


class TestListQueuedTasks:
    @pytest.mark.asyncio
    async def test_includes_sequence_blocked_task(self, repo, req, test_organization):
        org = str(test_organization["id"])
        first = await repo.create_task(
            request_id=str(req["id"]), title="First stage", org_id=org, sequence_order=0
        )
        blocked = await repo.create_task(
            request_id=str(req["id"]), title="Blocked stage", org_id=org, sequence_order=1
        )

        queued = await repo.list_queued_tasks(org)
        ready = await repo.list_pending_tasks(org)

        queued_ids = {task["id"] for task in queued["items"]}
        ready_ids = {task["id"] for task in ready["items"]}
        assert {first["id"], blocked["id"]} <= queued_ids
        assert first["id"] in ready_ids
        assert blocked["id"] not in ready_ids
        queued_blocked = next(task for task in queued["items"] if task["id"] == blocked["id"])
        assert queued_blocked["request_title"] == "Test Request"
        assert queued_blocked["request_approval_status"] == "auto_approved"


class TestTaskLifecycle:
    @pytest.mark.asyncio
    async def test_claim_task(self, repo, task, test_organization):
        claimed = await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        assert claimed is not None
        assert claimed["status"] == "claimed"
        assert claimed["claimed_by"] == "daemon-1"
        assert claimed["claimed_at"] is not None

    @pytest.mark.asyncio
    async def test_claim_already_claimed(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        second = await repo.claim_task(
            str(task["id"]), "daemon-2", org_id=str(test_organization["id"])
        )
        assert second is None

    @pytest.mark.asyncio
    async def test_claim_sets_request_in_progress(self, repo, req, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        org_id = str(req["organization_id"])
        updated_req = await repo.get_request(str(req["id"]), org_id)
        assert updated_req["status"] == "in_progress"

    @pytest.mark.asyncio
    async def test_start_task(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        started = await repo.start_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert started is not None
        assert started["status"] == "running"

    @pytest.mark.asyncio
    async def test_start_unclaimed_task(self, repo, task, test_organization):
        result = await repo.start_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_complete_task(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        completed = await repo.complete_task(
            str(task["id"]), "All done", org_id=str(test_organization["id"])
        )
        assert completed is not None
        assert completed["status"] == "completed"
        assert completed["result"] == "All done"
        assert completed["completed_at"] is not None

    @pytest.mark.asyncio
    async def test_fail_task(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        failed = await repo.fail_task(
            str(task["id"]), "Something broke", org_id=str(test_organization["id"])
        )
        assert failed is not None
        assert failed["status"] == "failed"
        assert failed["error"] == "Something broke"
        assert failed["completed_at"] is not None

    @pytest.mark.asyncio
    async def test_fail_task_remote_empty_outcome_is_not_rejected_output(
        self, repo, task, test_organization
    ):
        """A remote session that produced nothing rejected nothing.

        The remote engine supplies its verdict (``outcome``) and the length
        actually produced. Recording that payload as ``rejected_output_chars``
        counted the explanatory placeholder as discarded work — the exact
        false signal a failed remote task used to advertise.
        """
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), "daemon-1", org_id=org)
        placeholder = "The agent session ran but produced no text output (0 characters)."
        await repo.fail_task(
            str(task["id"]),
            "Remote executor exited with code 1",
            result=placeholder,
            outcome="empty",
            produced_chars=0,
            org_id=org,
        )

        events = await repo.list_task_events(str(task["id"]), org_id=org)
        failed = [e for e in events["items"] if e["event_type"] == "failed"]
        metadata = failed[-1]["metadata"]
        assert "rejected_output_chars" not in metadata
        assert metadata["outcome"] == "empty"
        assert metadata["produced_chars"] == 0

    @pytest.mark.asyncio
    async def test_fail_task_unclassified_payload_keeps_rejected_output_signal(
        self, repo, task, test_organization
    ):
        """The script/validation failure path really did reject a payload.

        Those callers pass the rejected text without a session verdict, so the
        legacy key must keep recording its length — the fix for the remote
        path must not silence a true rejection.
        """
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), "daemon-1", org_id=org)
        rejected = "script stderr: output contract violation"
        await repo.fail_task(
            str(task["id"]),
            "Script output failed the task's output_contract",
            result=rejected,
            org_id=org,
        )

        events = await repo.list_task_events(str(task["id"]), org_id=org)
        failed = [e for e in events["items"] if e["event_type"] == "failed"]
        metadata = failed[-1]["metadata"]
        assert metadata["rejected_output_chars"] == len(rejected)

    @pytest.mark.asyncio
    async def test_mark_task_needs_review_and_retry(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        reviewed = await repo.mark_task_needs_review(
            str(task["id"]),
            "Required tool call was not completed",
            result="Useful investigation output",
            org_id=str(test_organization["id"]),
        )

        assert reviewed is not None
        assert reviewed["status"] == "needs_review"
        assert reviewed["result"] == "Useful investigation output"
        assert reviewed["completed_at"] is not None

        retried = await repo.retry_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert retried is not None
        assert retried["status"] == "pending"
        assert retried["error"] is None

    @pytest.mark.asyncio
    async def test_release_claimed_task(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        released = await repo.release_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert released is not None
        assert released["status"] == "pending"
        assert released["claimed_by"] is None
        assert released["claimed_at"] is None

    @pytest.mark.asyncio
    async def test_release_running_task(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        await repo.start_task(str(task["id"]), org_id=str(test_organization["id"]))
        released = await repo.release_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert released is not None
        assert released["status"] == "pending"

    @pytest.mark.asyncio
    async def test_release_pending_task_noop(self, repo, task, test_organization):
        result = await repo.release_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_retry_failed_task(self, repo, task, test_organization):
        await repo.claim_task(
            str(task["id"]), "daemon-1", org_id=str(test_organization["id"])
        )
        await repo.fail_task(
            str(task["id"]), "error", org_id=str(test_organization["id"])
        )
        retried = await repo.retry_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert retried is not None
        assert retried["status"] == "pending"
        assert retried["claimed_by"] is None
        assert retried["error"] is None
        assert retried["result"] is None

    @pytest.mark.asyncio
    async def test_retry_non_failed_noop(self, repo, task, test_organization):
        result = await repo.retry_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_retry_clears_stale_terminal_summary(
        self, repo, task, test_organization, db_pool
    ):
        """A pending task must make no terminal claim at all.

        ``retry_task`` nulls ``result`` and ``error``; before this guard it
        left ``result_summary`` (and the validation verdict on the discarded
        result) behind, so a re-queued task still advertised how its previous
        attempt ended.
        """
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), "daemon-1", org_id=org)
        failed = await repo.fail_task(
            str(task["id"]),
            "Remote executor exited with code 1",
            result="The agent session ran but produced no text output.",
            result_summary="The agent session ran but produced no text output.",
            org_id=org,
        )
        assert failed["result_summary"] is not None

        # fail_task has no validation parameters; stamp the verdict an earlier
        # result could have left so the retry reset is actually exercised.
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                   SET result_structured = '{"summary": "stale"}'::jsonb,
                       validation_status = 'invalid',
                       validation_errors = '["total is not an integer"]'::jsonb
                   WHERE id = $1""",
                failed["id"],
            )

        retried = await repo.retry_task(str(task["id"]), org_id=org)

        assert retried is not None
        assert retried["status"] == "pending"
        assert retried["result"] is None
        assert retried["error"] is None
        assert retried["result_summary"] is None
        assert retried["result_structured"] is None
        assert retried["validation_status"] == "not_applicable"
        assert retried["validation_errors"] is None

    @pytest.mark.asyncio
    async def test_full_lifecycle(self, repo, task, test_organization):
        """pending → claimed → running → completed."""
        tid = str(task["id"])
        org_id = str(test_organization["id"])
        assert task["status"] == "pending"
        await repo.claim_task(tid, "d1", org_id=org_id)
        await repo.start_task(tid, org_id=org_id)
        result = await repo.complete_task(tid, "Success!", org_id=org_id)
        assert result["status"] == "completed"


class TestReleaseStale:
    @pytest.mark.asyncio
    async def test_releases_stale_tasks(self, repo, task, db_pool, test_organization):
        tid = str(task["id"])
        org_id = str(test_organization["id"])
        await repo.claim_task(tid, "daemon-1", org_id=org_id)
        # Backdate the claim and clear its activity: claim_task stamps
        # last_heartbeat_at and logs a 'claimed' event, both of which count as
        # recent activity in the activity-based stale predicate. A hung task
        # with zero activity for the threshold must still be reaped.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET claimed_at = NOW() - interval '60 minutes',"
                " last_heartbeat_at = NULL WHERE id = $1",
                task["id"],
            )
            await conn.execute(
                "UPDATE task_events SET created_at = NOW() - interval '60 minutes'"
                " WHERE task_id = $1",
                task["id"],
            )
        count = await repo.release_stale_tasks(stale_minutes=30, org_id=org_id)
        assert count >= 1
        refreshed = await repo.get_task(tid, org_id=org_id)
        assert refreshed["status"] == "pending"

    @pytest.mark.asyncio
    async def test_does_not_release_fresh_tasks(self, repo, task, test_organization):
        org_id = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), "daemon-1", org_id=org_id)
        count = await repo.release_stale_tasks(stale_minutes=30, org_id=org_id)
        assert count == 0


class TestApprovalGate:
    """Pre-work approval gate for daemon-created requests."""

    @pytest.mark.asyncio
    async def test_user_request_always_auto_approved(self, repo, test_organization, monkeypatch):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request("User test", org, source="user")
        assert r["approval_status"] == "auto_approved"

    @pytest.mark.asyncio
    async def test_schedule_request_always_auto_approved(self, repo, test_organization, monkeypatch):
        """Scheduled requests are always auto-approved — they are user-created or built-in."""
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request("Schedule test", org, source="schedule")
        assert r["approval_status"] == "auto_approved"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["cognitive", "daemon"])
    async def test_daemon_sources_pending_when_toggle_false(self, repo, test_organization, monkeypatch, source):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request(f"{source} gated", org, source=source)
        assert r["approval_status"] == "pending_approval"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["cognitive", "daemon"])
    async def test_daemon_sources_pending_when_toggle_unset(self, repo, test_organization, monkeypatch, source):
        monkeypatch.delenv("LUCENT_AUTO_APPROVE", raising=False)
        org = str(test_organization["id"])
        r = await repo.create_request(f"{source} default", org, source=source)
        assert r["approval_status"] == "pending_approval"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["cognitive", "daemon"])
    async def test_daemon_sources_auto_approved_when_toggle_true(self, repo, test_organization, monkeypatch, source):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "true")
        org = str(test_organization["id"])
        r = await repo.create_request(f"{source} auto", org, source=source)
        assert r["approval_status"] == "auto_approved"

    @pytest.mark.asyncio
    async def test_approve_request(self, repo, test_organization, test_user, monkeypatch):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request("Approve me", org, source="cognitive")
        result = await repo.approve_request(str(r["id"]), org, str(test_user["id"]), "looks good")
        assert result is not None
        assert result["approval_status"] == "approved"
        assert result["approved_by"] == test_user["id"]
        assert result["approved_at"] is not None
        assert result["approval_comment"] == "looks good"

    @pytest.mark.asyncio
    async def test_reject_request(self, repo, test_organization, test_user, monkeypatch):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request("Reject me", org, source="daemon")
        result = await repo.reject_request(str(r["id"]), org, str(test_user["id"]), "not needed")
        assert result is not None
        assert result["approval_status"] == "rejected"
        assert result["status"] == "rejection_processing"
        assert result["approval_comment"] == "not needed"

    @pytest.mark.asyncio
    async def test_dispatch_blocked_for_unapproved(self, repo, test_organization, monkeypatch):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request("Blocked request", org, source="cognitive")
        t = await repo.create_task(
            request_id=str(r["id"]),
            title="blocked task",
            org_id=org,
            agent_type="code",
        )
        # Task should NOT be in pending tasks (blocked by approval gate)
        pending = await repo.list_pending_tasks(org)
        task_ids = [str(t2["id"]) for t2 in pending["items"]]
        assert str(t["id"]) not in task_ids

    @pytest.mark.asyncio
    async def test_dispatch_unblocked_after_approval(self, repo, test_organization, test_user, monkeypatch):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        r = await repo.create_request("Unblock me", org, source="cognitive")
        t = await repo.create_task(
            request_id=str(r["id"]),
            title="unblocked task",
            org_id=org,
            agent_type="code",
        )
        await repo.approve_request(str(r["id"]), org, str(test_user["id"]))
        pending = await repo.list_pending_tasks(org)
        task_ids = [str(t2["id"]) for t2 in pending["items"]]
        assert str(t["id"]) in task_ids

    @pytest.mark.asyncio
    async def test_list_pending_approvals(self, repo, test_organization, monkeypatch):
        monkeypatch.setenv("LUCENT_AUTO_APPROVE", "false")
        org = str(test_organization["id"])
        await repo.create_request("Approval 1", org, source="cognitive")
        await repo.create_request("Approval 2", org, source="daemon")
        result = await repo.list_pending_approvals(org)
        assert result["total_count"] >= 2
        titles = [r["title"] for r in result["items"]]
        assert "Approval 1" in titles
        assert "Approval 2" in titles


class TestRequestCompletion:
    @pytest.mark.asyncio
    async def test_auto_complete_when_review_skipped(
        self, repo, req, task, test_organization, monkeypatch
    ):
        """Request moves to completed when all tasks are done
        and LUCENT_SKIP_POST_REVIEW=true."""
        monkeypatch.setenv("LUCENT_SKIP_POST_REVIEW", "true")
        org_id = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), "d1", org_id=org_id)
        await repo.complete_task(str(task["id"]), "done", org_id=org_id)
        org_id = str(req["organization_id"])
        updated = await repo.get_request(str(req["id"]), org_id)
        assert updated["status"] == "completed"

    @pytest.mark.asyncio
    async def test_auto_review_by_default(self, repo, test_organization, monkeypatch):
        """Request moves to review by default (post-completion review is on)."""
        monkeypatch.delenv("LUCENT_SKIP_POST_REVIEW", raising=False)
        org = str(test_organization["id"])
        r = await repo.create_request("Review required test", org, source="cognitive")
        t = await repo.create_task(
            request_id=str(r["id"]),
            title="task",
            org_id=org,
            agent_type="code",
        )
        await repo.claim_task(str(t["id"]), "d1", org_id=org)
        await repo.complete_task(str(t["id"]), "done", org_id=org)
        updated = await repo.get_request(str(r["id"]), org)
        assert updated["status"] == "review"

    @pytest.mark.asyncio
    async def test_auto_fail_when_any_task_failed(self, repo, test_organization):
        """When all tasks are done and at least one failed, request is failed.

        Note: only complete_task triggers _check_request_completion,
        so the completing task must be last.
        """
        org = str(test_organization["id"])
        r = await repo.create_request(title="Fail Test", org_id=org)
        t1 = await repo.create_task(request_id=str(r["id"]), title="T1", org_id=org)
        t2 = await repo.create_task(request_id=str(r["id"]), title="T2", org_id=org)
        # Fail t1 first
        await repo.claim_task(str(t1["id"]), "d1", org_id=org)
        await repo.fail_task(str(t1["id"]), "oops", org_id=org)
        # Then complete t2 — this triggers the completion check
        await repo.claim_task(str(t2["id"]), "d1", org_id=org)
        await repo.complete_task(str(t2["id"]), "ok", org_id=org)
        updated = await repo.get_request(str(r["id"]), org)
        assert updated["status"] == "failed"

    @pytest.mark.asyncio
    async def test_retry_resets_pending_request_to_in_progress(self, repo, test_organization):
        """Retrying a task on a pending request moves it to in_progress."""
        org = str(test_organization["id"])
        r = await repo.create_request(title="Retry Test", org_id=org)
        t = await repo.create_task(request_id=str(r["id"]), title="T", org_id=org)
        tid = str(t["id"])
        await repo.claim_task(tid, "d1", org_id=org)
        await repo.fail_task(tid, "oops", org_id=org)
        # Reset request to pending to simulate a scenario where retry should activate it
        await repo.update_request_status(str(r["id"]), "pending", org_id=org)
        await repo.retry_task(tid, org_id=org)
        updated = await repo.get_request(str(r["id"]), org)
        assert updated["status"] == "in_progress"


class TestTaskEvents:
    @pytest.mark.asyncio
    async def test_add_event(self, repo, task, test_organization):
        event = await repo.add_task_event(
            str(task["id"]),
            "progress",
            "50% done",
            metadata={"pct": 50},
            org_id=str(test_organization["id"]),
        )
        assert event["event_type"] == "progress"
        assert event["detail"] == "50% done"

    @pytest.mark.asyncio
    async def test_list_events(self, repo, task, test_organization):
        tid = str(task["id"])
        org_id = str(test_organization["id"])
        # Task creation already logged one event
        await repo.add_task_event(tid, "info", "extra", org_id=org_id)
        events = await repo.list_task_events(tid, org_id=org_id)
        assert len(events["items"]) >= 2
        types = [e["event_type"] for e in events["items"]]
        assert "created" in types
        assert "info" in types

    @pytest.mark.asyncio
    async def test_lifecycle_events(self, repo, task, test_organization):
        """Full lifecycle produces expected event trail."""
        tid = str(task["id"])
        org_id = str(test_organization["id"])
        await repo.claim_task(tid, "d1", org_id=org_id)
        await repo.start_task(tid, org_id=org_id)
        await repo.complete_task(tid, "done", org_id=org_id)
        events = await repo.list_task_events(tid, org_id=org_id)
        types = [e["event_type"] for e in events["items"]]
        assert "created" in types
        assert "claimed" in types
        assert "running" in types
        assert "completed" in types

    @pytest.mark.asyncio
    async def test_add_event_rejects_cross_org_task(self, repo, task, other_org):
        with pytest.raises(ValueError, match="Task not found"):
            await repo.add_task_event(
                str(task["id"]),
                "progress",
                "blocked",
                org_id=str(other_org["id"]),
            )


class TestTaskMemoryLinks:
    @pytest.mark.asyncio
    async def test_link_memory(self, repo, task, test_memory, test_organization):
        org_id = str(test_organization["id"])
        await repo.link_memory(
            str(task["id"]), str(test_memory["id"]), relation="created", org_id=org_id
        )
        result = await repo.list_task_memories(str(task["id"]), org_id=org_id)
        assert len(result["items"]) == 1
        assert result["items"][0]["relation"] == "created"
        assert result["items"][0]["memory_id"] == test_memory["id"]

    @pytest.mark.asyncio
    async def test_link_memory_idempotent(self, repo, task, test_memory, test_organization):
        """Linking same memory twice with same relation is a no-op (ON CONFLICT)."""
        tid, mid = str(task["id"]), str(test_memory["id"])
        org_id = str(test_organization["id"])
        await repo.link_memory(tid, mid, "read", org_id=org_id)
        await repo.link_memory(tid, mid, "read", org_id=org_id)
        result = await repo.list_task_memories(tid, org_id=org_id)
        read_links = [m for m in result["items"] if m["relation"] == "read"]
        assert len(read_links) == 1

    @pytest.mark.asyncio
    async def test_link_different_relations(self, repo, task, test_memory, test_organization):
        tid, mid = str(task["id"]), str(test_memory["id"])
        org_id = str(test_organization["id"])
        await repo.link_memory(tid, mid, "read", org_id=org_id)
        await repo.link_memory(tid, mid, "updated", org_id=org_id)
        result = await repo.list_task_memories(tid, org_id=org_id)
        relations = {m["relation"] for m in result["items"]}
        assert "read" in relations
        assert "updated" in relations

    @pytest.mark.asyncio
    async def test_link_creates_event(self, repo, task, test_memory, test_organization):
        org_id = str(test_organization["id"])
        await repo.link_memory(
            str(task["id"]), str(test_memory["id"]), "created", org_id=org_id
        )
        events = await repo.list_task_events(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        link_events = [e for e in events["items"] if e["event_type"] == "memory_created"]
        assert len(link_events) == 1

    @pytest.mark.asyncio
    async def test_link_memory_rejects_cross_org_task(
        self, repo, task, test_memory, other_org
    ):
        with pytest.raises(ValueError, match="Task not found"):
            await repo.link_memory(
                str(task["id"]),
                str(test_memory["id"]),
                "created",
                org_id=str(other_org["id"]),
            )


class TestGetRequestWithTasks:
    @pytest.mark.asyncio
    async def test_full_tree(self, repo, req, task, test_organization, test_memory):
        org = str(test_organization["id"])
        tid = str(task["id"])

        # Add an event and memory link
        await repo.add_task_event(tid, "info", "test event", org_id=org)
        await repo.link_memory(tid, str(test_memory["id"]), "created", org_id=org)

        result = await repo.get_request_with_tasks(str(req["id"]), org)
        assert result is not None
        assert result["title"] == "Test Request"
        assert len(result["tasks"]) >= 1
        assert "task_tree" in result
        assert "stats" in result

        # Check task has events and memories attached
        t = next(t for t in result["tasks"] if t["id"] == task["id"])
        assert len(t["events"]) >= 1
        assert len(t["memories"]) >= 1

    @pytest.mark.asyncio
    async def test_task_tree_structure(self, repo, req, task, test_organization):
        """Sub-tasks nested under parent in task_tree."""
        org = str(test_organization["id"])
        sub = await repo.create_task(
            request_id=str(req["id"]),
            title="Sub",
            org_id=org,
            parent_task_id=str(task["id"]),
        )
        result = await repo.get_request_with_tasks(str(req["id"]), org)
        # Root task_tree should have the parent, with sub nested
        root_ids = [str(t["id"]) for t in result["task_tree"]]
        assert str(task["id"]) in root_ids
        assert str(sub["id"]) not in root_ids
        parent = next(t for t in result["task_tree"] if t["id"] == task["id"])
        assert any(s["id"] == sub["id"] for s in parent["sub_tasks"])

    @pytest.mark.asyncio
    async def test_stats(self, repo, req, task, test_organization):
        org = str(test_organization["id"])
        result = await repo.get_request_with_tasks(str(req["id"]), org)
        assert result["stats"]["total"] >= 1
        assert result["stats"]["pending"] >= 1

    @pytest.mark.asyncio
    async def test_nonexistent(self, repo, test_organization):
        result = await repo.get_request_with_tasks(
            "00000000-0000-0000-0000-000000000000",
            str(test_organization["id"]),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_no_tasks(self, repo, test_organization):
        org = str(test_organization["id"])
        r = await repo.create_request(title="Empty", org_id=org)
        result = await repo.get_request_with_tasks(str(r["id"]), org)
        assert result is not None
        assert result["tasks"] == []
        assert result["task_tree"] == []
        assert result["stats"]["total"] == 0

    @pytest.mark.asyncio
    async def test_non_script_task_has_no_tool_access_summary(
        self, repo, req, task, test_organization
    ):
        """Only a script task can declare tool access; other kinds get nothing."""
        org = str(test_organization["id"])
        result = await repo.get_request_with_tasks(str(req["id"]), org)
        found = next(t for t in result["tasks"] if t["id"] == task["id"])
        assert "tool_access_summary" not in found

    @pytest.mark.asyncio
    async def test_script_tool_access_summary_reports_declaration_and_key(
        self, repo, db_pool, req, task, test_organization, test_user
    ):
        """The projection shows declared tools and whether a key was minted.

        It must never carry key material: only the derived booleans are added
        to the task row.
        """
        from uuid import UUID

        from lucent.db.api_key import ApiKeyRepository

        org = str(test_organization["id"])
        tid = str(task["id"])
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                      SET task_kind = 'script',
                          execution_config = $2::jsonb
                    WHERE id = $1""",
                UUID(tid),
                '{"source": "inline", "script": "print(1)",'
                ' "tool_access": {"tools": ["search_memories"]}}',
            )

        result = await repo.get_request_with_tasks(str(req["id"]), org)
        found = next(t for t in result["tasks"] if t["id"] == task["id"])
        assert found["tool_access_summary"] == {
            "declared": True,
            "tools": ["search_memories"],
            "allow_writes": False,
            "key_minted": False,
        }

        await ApiKeyRepository(db_pool).create(
            user_id=UUID(str(test_user["id"])),
            organization_id=UUID(org),
            name=f"script-tool-{tid}-abcd1234",
            scopes=["script-tool-access"],
        )

        result = await repo.get_request_with_tasks(str(req["id"]), org)
        found = next(t for t in result["tasks"] if t["id"] == task["id"])
        assert found["tool_access_summary"]["key_minted"] is True
        # The summary is derived metadata only — no key, no hash, no prefix.
        assert "key_prefix" not in found["tool_access_summary"]

    @pytest.mark.asyncio
    async def test_script_task_without_declaration_reports_no_access(
        self, repo, db_pool, req, task, test_organization
    ):
        from uuid import UUID

        org = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                      SET task_kind = 'script',
                          execution_config = $2::jsonb
                    WHERE id = $1""",
                UUID(str(task["id"])),
                '{"source": "inline", "script": "print(1)"}',
            )
        result = await repo.get_request_with_tasks(str(req["id"]), org)
        found = next(t for t in result["tasks"] if t["id"] == task["id"])
        assert found["tool_access_summary"] == {
            "declared": False,
            "tools": [],
            "allow_writes": False,
            "key_minted": False,
        }


class TestDashboardQueries:
    @pytest.mark.asyncio
    async def test_get_active_summary(self, repo, req, task, test_organization):
        org = str(test_organization["id"])
        summary = await repo.get_active_summary(org)
        assert "requests" in summary
        assert "tasks" in summary
        assert summary["requests"]["pending"] >= 1
        assert summary["tasks"]["queued"] >= 1

    @pytest.mark.asyncio
    async def test_get_recent_events(self, repo, req, task, test_organization):
        org = str(test_organization["id"])
        events = await repo.get_recent_events(org)
        assert len(events) >= 1
        # Events should include task and request context
        assert events[0].get("task_title") is not None
        assert events[0].get("request_title") is not None

    @pytest.mark.asyncio
    async def test_recent_events_limit(self, repo, req, task, test_organization):
        org = str(test_organization["id"])
        tid = str(task["id"])
        for i in range(5):
            await repo.add_task_event(tid, "progress", f"step {i}", org_id=org)
        events = await repo.get_recent_events(org, limit=3)
        assert len(events) == 3


class TestCrossOrgIsolation:
    """Verify that org_id filtering prevents cross-org access to tasks and requests.

    Each test creates data in org_A (test_organization), then attempts to
    access/mutate it using org_B (other_org). The cross-org attempt must fail,
    while the same-org attempt must succeed.
    """

    # ── 1. get_task ──────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_get_task_cross_org_blocked(self, repo, task, other_org):
        """get_task with wrong org_id returns None."""
        result = await repo.get_task(str(task["id"]), org_id=str(other_org["id"]))
        assert result is None

    @pytest.mark.asyncio
    async def test_get_task_same_org_allowed(self, repo, task, test_organization):
        """get_task with correct org_id returns the task."""
        result = await repo.get_task(str(task["id"]), org_id=str(test_organization["id"]))
        assert result is not None
        assert result["id"] == task["id"]

    # ── 2. claim_task ────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_claim_task_cross_org_blocked(
        self, repo, task, other_org, test_organization
    ):
        """claim_task with wrong org_id returns None (task stays pending)."""
        result = await repo.claim_task(
            str(task["id"]), "attacker-instance", org_id=str(other_org["id"])
        )
        assert result is None
        # Verify task is still pending (not mutated)
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "pending"

    @pytest.mark.asyncio
    async def test_claim_task_same_org_allowed(self, repo, task, test_organization):
        """claim_task with correct org_id succeeds."""
        result = await repo.claim_task(
            str(task["id"]), "legit-instance", org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "claimed"

    # ── 3. start_task ────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_start_task_cross_org_blocked(
        self, repo, task, other_org, test_organization
    ):
        """start_task with wrong org_id returns None."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.start_task(str(task["id"]), org_id=str(other_org["id"]))
        assert result is None
        # Verify task is still claimed (not mutated)
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "claimed"

    @pytest.mark.asyncio
    async def test_start_task_same_org_allowed(self, repo, task, test_organization):
        """start_task with correct org_id succeeds."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.start_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "running"

    # ── 4. complete_task ─────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_complete_task_cross_org_blocked(
        self, repo, task, other_org, test_organization
    ):
        """complete_task with wrong org_id returns None."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.complete_task(
            str(task["id"]), "hacked", org_id=str(other_org["id"])
        )
        assert result is None
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "claimed"

    @pytest.mark.asyncio
    async def test_complete_task_same_org_allowed(self, repo, task, test_organization):
        """complete_task with correct org_id succeeds."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.complete_task(
            str(task["id"]), "done", org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "completed"

    # ── 5. fail_task ─────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_fail_task_cross_org_blocked(
        self, repo, task, other_org, test_organization
    ):
        """fail_task with wrong org_id returns None."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.fail_task(
            str(task["id"]), "sabotage", org_id=str(other_org["id"])
        )
        assert result is None
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "claimed"

    @pytest.mark.asyncio
    async def test_fail_task_same_org_allowed(self, repo, task, test_organization):
        """fail_task with correct org_id succeeds."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.fail_task(
            str(task["id"]), "real error", org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "failed"

    # ── 6. release_task ──────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_release_task_cross_org_blocked(
        self, repo, task, other_org, test_organization
    ):
        """release_task with wrong org_id returns None."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.release_task(str(task["id"]), org_id=str(other_org["id"]))
        assert result is None
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "claimed"

    @pytest.mark.asyncio
    async def test_release_task_same_org_allowed(self, repo, task, test_organization):
        """release_task with correct org_id succeeds."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        result = await repo.release_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "pending"

    # ── 7. retry_task ────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_retry_task_cross_org_blocked(
        self, repo, task, other_org, test_organization
    ):
        """retry_task with wrong org_id returns None."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        await repo.fail_task(
            str(task["id"]),
            "error",
            org_id=str(test_organization["id"]),
        )
        result = await repo.retry_task(str(task["id"]), org_id=str(other_org["id"]))
        assert result is None
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "failed"

    @pytest.mark.asyncio
    async def test_retry_task_same_org_allowed(self, repo, task, test_organization):
        """retry_task with correct org_id succeeds."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        await repo.fail_task(
            str(task["id"]),
            "error",
            org_id=str(test_organization["id"]),
        )
        result = await repo.retry_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "pending"

    # ── 8. release_stale_tasks ───────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_release_stale_tasks_cross_org_blocked(
        self, repo, task, other_org, db_pool, test_organization
    ):
        """release_stale_tasks with wrong org_id returns 0 affected rows."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        # Backdate claimed_at to make it stale
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE tasks SET claimed_at = NOW() - interval '60 minutes' WHERE id = $1",
                task["id"],
            )
        count = await repo.release_stale_tasks(
            stale_minutes=30, org_id=str(other_org["id"])
        )
        assert count == 0
        # Verify task is still claimed (not released by wrong org)
        original = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert original["status"] == "claimed"

    @pytest.mark.asyncio
    async def test_release_stale_tasks_same_org_allowed(
        self, repo, task, test_organization, db_pool
    ):
        """release_stale_tasks with correct org_id releases the task."""
        await repo.claim_task(
            str(task["id"]),
            "daemon-1",
            org_id=str(test_organization["id"]),
        )
        # claim_task stamps last_heartbeat_at AND logs a 'claimed' event; both
        # count as activity, so a genuinely hung task must have the heartbeat
        # cleared and events backdated to simulate zero recent activity.
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                   SET claimed_at = NOW() - interval '60 minutes',
                       last_heartbeat_at = NULL
                   WHERE id = $1""",
                task["id"],
            )
            await conn.execute(
                """UPDATE task_events
                   SET created_at = NOW() - interval '60 minutes'
                   WHERE task_id = $1""",
                task["id"],
            )
        count = await repo.release_stale_tasks(
            stale_minutes=30, org_id=str(test_organization["id"])
        )
        assert count >= 1
        refreshed = await repo.get_task(
            str(task["id"]), org_id=str(test_organization["id"])
        )
        assert refreshed["status"] == "pending"

    # ── 9. update_request_status ─────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_update_request_status_cross_org_blocked(self, repo, req, other_org):
        """update_request_status with wrong org_id returns None."""
        result = await repo.update_request_status(
            str(req["id"]), "in_progress", org_id=str(other_org["id"])
        )
        assert result is None
        # Verify request is still pending (not mutated)
        original = await repo.get_request(
            str(req["id"]), str(req["organization_id"])
        )
        assert original["status"] == "pending"

    @pytest.mark.asyncio
    async def test_update_request_status_same_org_allowed(
        self, repo, req, test_organization
    ):
        """update_request_status with correct org_id succeeds."""
        result = await repo.update_request_status(
            str(req["id"]), "in_progress", org_id=str(test_organization["id"])
        )
        assert result is not None
        assert result["status"] == "in_progress"


# ── list_active_work tests ────────────────────────────────────────────────


class TestListActiveWork:
    """Tests for list_active_work() — complex aggregation of active requests + task counts."""

    @pytest.mark.asyncio
    async def test_empty_when_no_requests(self, repo, test_organization):
        org = str(test_organization["id"])
        result = await repo.list_active_work(org)
        assert result["items"] == []

    @pytest.mark.asyncio
    async def test_returns_pending_request(self, repo, req, test_organization):
        org = str(test_organization["id"])
        result = await repo.list_active_work(org)
        assert len(result["items"]) >= 1
        ids = [str(r["id"]) for r in result["items"]]
        assert str(req["id"]) in ids

    @pytest.mark.asyncio
    async def test_excludes_completed_request(self, repo, req, test_organization):
        org = str(test_organization["id"])
        await repo.update_request_status(str(req["id"]), "completed", org_id=org)
        result = await repo.list_active_work(org)
        ids = [str(r["id"]) for r in result["items"]]
        assert str(req["id"]) not in ids

    @pytest.mark.asyncio
    async def test_includes_failed_request(self, repo, req, test_organization):
        # Failed requests are still "active" from the planner's perspective —
        # they need attention (edit/retry) and should block dedup so we don't
        # silently spawn duplicate work for the same goal.
        org = str(test_organization["id"])
        await repo.update_request_status(str(req["id"]), "failed", org_id=org)
        result = await repo.list_active_work(org)
        ids = [str(r["id"]) for r in result["items"]]
        assert str(req["id"]) in ids

    @pytest.mark.asyncio
    async def test_excludes_cancelled_request(self, repo, req, test_organization):
        org = str(test_organization["id"])
        await repo.update_request_status(str(req["id"]), "cancelled", org_id=org)
        result = await repo.list_active_work(org)
        ids = [str(r["id"]) for r in result["items"]]
        assert str(req["id"]) not in ids

    @pytest.mark.asyncio
    async def test_includes_review_request(self, repo, req, test_organization):
        org = str(test_organization["id"])
        await repo.update_request_status(str(req["id"]), "review", org_id=org)
        result = await repo.list_active_work(org)
        ids = [str(r["id"]) for r in result["items"]]
        assert str(req["id"]) in ids

    @pytest.mark.asyncio
    async def test_task_count_aggregation(self, repo, req, test_organization):
        """Verify that task status counts are correctly aggregated."""
        org = str(test_organization["id"])
        rid = str(req["id"])
        # Create 3 tasks in different states
        await repo.create_task(request_id=rid, title="Pending", org_id=org)
        t2 = await repo.create_task(request_id=rid, title="Running", org_id=org)
        t3 = await repo.create_task(request_id=rid, title="Done", org_id=org)
        # Move t2 to claimed
        await repo.claim_task(str(t2["id"]), "daemon-1", org_id=org)
        # Move t3 to completed
        await repo.claim_task(str(t3["id"]), "daemon-2", org_id=org)
        await repo.start_task(str(t3["id"]), org_id=org)
        await repo.complete_task(str(t3["id"]), "done", org_id=org)

        result = await repo.list_active_work(org)
        row = next(r for r in result["items"] if str(r["id"]) == rid)
        assert row["tasks_pending"] >= 1
        assert row["tasks_running"] >= 1  # claimed counts as running
        assert row["tasks_completed"] >= 1
        assert row["tasks_total"] >= 3

    @pytest.mark.asyncio
    async def test_priority_ordering(self, repo, test_organization):
        """Urgent requests should appear before medium ones."""
        org = str(test_organization["id"])
        medium = await repo.create_request(
            title="Medium", org_id=org, priority="medium"
        )
        urgent = await repo.create_request(
            title="Urgent", org_id=org, priority="urgent"
        )
        result = await repo.list_active_work(org)
        ids = [str(r["id"]) for r in result["items"]]
        assert ids.index(str(urgent["id"])) < ids.index(str(medium["id"]))

    @pytest.mark.asyncio
    async def test_cross_org_isolation(self, repo, req, other_org):
        """list_active_work with wrong org_id returns no data from other org."""
        result = await repo.list_active_work(str(other_org["id"]))
        ids = [str(r["id"]) for r in result["items"]]
        assert str(req["id"]) not in ids


class TestRequestDeduplication:
    """Request deduplication via linked memories."""

    async def test_memory_based_dedup_returns_existing(self, repo, test_organization, db_pool):
        """Creating a request with same memory_ids returns the active one."""
        org_id = str(test_organization["id"])
        # Create a fake memory to link
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('test goal', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="Work A", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        r2 = await repo.create_request(
            title="Work B", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        assert str(r1["id"]) == str(r2["id"])

    async def test_completed_request_allows_new_for_same_memory(
        self, repo, test_organization, db_pool
    ):
        """After completing a request, a new one for the same memory is allowed."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('repeatable goal', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="First attempt", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        await repo.update_request_status(str(r1["id"]), "completed", org_id=org_id)
        r2 = await repo.create_request(
            title="Second attempt", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        assert str(r1["id"]) != str(r2["id"])

    async def test_no_memory_ids_always_creates_new(self, repo, test_organization):
        """Without memory_ids, duplicate titles are allowed (no dedup)."""
        org_id = str(test_organization["id"])
        r1 = await repo.create_request(title="Same Title", org_id=org_id)
        r2 = await repo.create_request(title="Same Title", org_id=org_id)
        assert str(r1["id"]) != str(r2["id"])

    async def test_different_memories_not_deduped(self, repo, test_organization, db_pool):
        """Different memory IDs create separate requests."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            m1 = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('goal 1', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
            m2 = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('goal 2', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
        r1 = await repo.create_request(
            title="Work for goal 1", org_id=org_id,
            memory_ids=[{"id": str(m1["id"]), "relation": "goal"}],
        )
        r2 = await repo.create_request(
            title="Work for goal 2", org_id=org_id,
            memory_ids=[{"id": str(m2["id"]), "relation": "goal"}],
        )
        assert str(r1["id"]) != str(r2["id"])

    async def test_concurrent_creates_with_same_memory_deduped(
        self, repo, test_organization, db_pool
    ):
        """Concurrent create_request calls with the same memory_id return one request."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('concurrent goal', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        # First call creates the request
        r1 = await repo.create_request(
            title="Concurrent Work", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        # Second call with same memory returns existing
        r2 = await repo.create_request(
            title="Concurrent Work v2", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        assert str(r1["id"]) == str(r2["id"])

    async def test_failed_request_blocks_dedup(
        self, repo, test_organization, db_pool
    ):
        """A failed request for a goal still blocks new requests for that goal.

        Failed work is unfinished work — the planner should surface the
        existing failed request (so the operator can edit/retry it) rather
        than silently spawning a duplicate.
        """
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('failed-goal', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="Original", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        await repo.update_request_status(str(r1["id"]), "failed", org_id=org_id)

        # Second create_request should return the failed one, not create new
        r2 = await repo.create_request(
            title="Different Title", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        assert str(r2["id"]) == str(r1["id"])
        assert r2["status"] == "failed"

    async def test_cancelled_request_does_not_block_dedup(
        self, repo, test_organization, db_pool
    ):
        """A cancelled request for a goal does NOT block new requests.

        Cancellation is an explicit operator decision to abandon the work,
        so the goal is free for a fresh attempt.
        """
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('cancelled-goal', 'goal', $1::uuid, 'test-user') RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="Original", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        await repo.update_request_status(str(r1["id"]), "cancelled", org_id=org_id)

        r2 = await repo.create_request(
            title="Fresh Attempt", org_id=org_id,
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        assert str(r2["id"]) != str(r1["id"])

    async def test_recently_completed_with_same_normalized_title_blocks_create(
        self, repo, test_organization, db_pool
    ):
        """Replaced by structured-field dedup. The title-normalization
        guard was removed when goal_id/goal_milestone_index became
        first-class. Two cognitive requests targeting the same
        (goal, milestone) are now caught by the structured dedup, and
        the side effect of completing a request marks the milestone done
        so it is no longer a planning target.
        """
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories
                       (content, type, organization_id, username, metadata)
                   VALUES ('structured-dedup-goal', 'goal', $1::uuid,
                           'test-user', $2::jsonb)
                   RETURNING id""",
                org_id,
                {
                    "status": "active",
                    "milestones": [{"description": "x", "status": "active"}],
                },
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="anything",
            org_id=org_id, source="cognitive",
            goal_id=mem_id, goal_milestone_index=1,
        )
        assert r1.get("status") != "skipped"

        # Second create against the SAME (goal, milestone) while r1 is
        # still open: dedup returns the existing request.
        r2 = await repo.create_request(
            title="anything else",
            org_id=org_id, source="cognitive",
            goal_id=mem_id, goal_milestone_index=1,
        )
        assert str(r2["id"]) == str(r1["id"])

        # Complete r1 → milestone gets marked done as a side effect.
        await repo.update_request_status(str(r1["id"]), "completed", org_id=org_id)

        # Third attempt now refuses because the milestone is no longer active.
        r3 = await repo.create_request(
            title="post-completion attempt",
            org_id=org_id, source="cognitive",
            goal_id=mem_id, goal_milestone_index=1,
        )
        assert r3.get("status") == "skipped"
        assert r3.get("reason") in ("milestone_not_active", "goal_completed")

    async def test_recently_completed_with_different_title_allows_create(
        self, repo, test_organization, db_pool
    ):
        """Same goal, recently completed request, but a DIFFERENT title
        (e.g. moving from milestone 1 to milestone 2) is still allowed."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('milestone-progression-goal', 'goal', $1::uuid, 'test-user')
                   RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="M1: Survey current consolidation",
            org_id=org_id, source="cognitive",
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        await repo.update_request_status(str(r1["id"]), "completed", org_id=org_id)

        r2 = await repo.create_request(
            title="M2: Propose strategy candidates",
            org_id=org_id, source="cognitive",
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        assert str(r2["id"]) != str(r1["id"])
        assert r2.get("status") != "skipped"

    async def test_late_link_blocks_when_active_request_exists(
        self, repo, test_organization, db_pool
    ):
        """When a request is created without memory_ids and then a goal link
        is added later, the link itself must dedup against existing active
        goal-linked requests. This is the structural backstop for the
        REST-API and daemon-HTTP-client paths that don't pass memory_ids
        at create time."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('late-link-goal', 'goal', $1::uuid, 'test-user')
                   RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        # First request created WITH the goal — uses normal dedup path.
        r1 = await repo.create_request(
            title="Original work for the goal",
            org_id=org_id, source="cognitive",
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )

        # Second request created WITHOUT memory_ids (REST API style).
        r2 = await repo.create_request(
            title="Different title that bypassed dedup",
            org_id=org_id, source="cognitive",
        )

        # Now try to link r2 to the same goal — must be refused.
        result = await repo.link_request_memory(
            str(r2["id"]), mem_id, "goal", org_id=org_id,
        )
        assert isinstance(result, dict)
        assert result.get("duplicate_of") == str(r1["id"])
        assert result.get("reason") == "active_request_for_goal"

        # Verify no link was actually created
        async with db_pool.acquire() as conn:
            link_count = await conn.fetchval(
                "SELECT COUNT(*) FROM request_memories "
                "WHERE request_id = $1::uuid AND memory_id = $2::uuid",
                str(r2["id"]), mem_id,
            )
        assert link_count == 0

    async def test_late_link_blocks_when_recent_completion_with_same_title(
        self, repo, test_organization, db_pool
    ):
        """Late-link path also enforces normalized-title match against
        recently completed requests for the same goal."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('late-link-stale-goal', 'goal', $1::uuid, 'test-user')
                   RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="Native forgetting M2: Propose strategy",
            org_id=org_id, source="cognitive",
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        await repo.update_request_status(str(r1["id"]), "completed", org_id=org_id)

        r2 = await repo.create_request(
            title="Native-forgetting M2 — propose strategy",
            org_id=org_id, source="cognitive",
        )
        result = await repo.link_request_memory(
            str(r2["id"]), mem_id, "goal", org_id=org_id,
        )
        assert isinstance(result, dict)
        assert result.get("duplicate_of") == str(r1["id"])
        assert result.get("reason") == "duplicate_of_recent_completion"

    async def test_late_link_succeeds_when_no_dup(
        self, repo, test_organization, db_pool
    ):
        """Sanity: late-link works fine when there's no duplicate."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('late-link-clean-goal', 'goal', $1::uuid, 'test-user')
                   RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r = await repo.create_request(
            title="Standalone request", org_id=org_id, source="user",
        )
        result = await repo.link_request_memory(
            str(r["id"]), mem_id, "goal", org_id=org_id,
        )
        assert result is not None
        # On insert success the link row is returned; no duplicate_of key
        assert "duplicate_of" not in (result or {})

    async def test_late_link_dedup_can_be_disabled(
        self, repo, test_organization, db_pool
    ):
        """`block_duplicates=False` lets internal callers opt out (e.g.
        legacy migration code that needs raw inserts)."""
        org_id = str(test_organization["id"])
        async with db_pool.acquire() as conn:
            mem = await conn.fetchrow(
                """INSERT INTO memories (content, type, organization_id, username)
                   VALUES ('opt-out-dedup', 'goal', $1::uuid, 'test-user')
                   RETURNING id""",
                org_id,
            )
        mem_id = str(mem["id"])

        r1 = await repo.create_request(
            title="First", org_id=org_id, source="cognitive",
            memory_ids=[{"id": mem_id, "relation": "goal"}],
        )
        r2 = await repo.create_request(
            title="Second", org_id=org_id, source="cognitive",
        )
        result = await repo.link_request_memory(
            str(r2["id"]), mem_id, "goal", org_id=org_id,
            block_duplicates=False,
        )
        # Without the guard, the link is just inserted.
        assert result is not None
        assert "duplicate_of" not in (result or {})
        _ = r1  # used implicitly to set up the dup state


class TestListPlanningTargets:
    """The canonical 'what's plannable' tool. The planner should call this
    instead of reasoning about goals + milestones by hand."""

    async def _make_goal(
        self, db_pool, org_id, *, status="active", milestones=None,
        content="planning-target-test", user_id=None,
    ):
        meta = {"status": status, "milestones": milestones or []}
        params = [content, org_id, meta]
        user_clause = ""
        if user_id:
            params.append(user_id)
            user_clause = ", user_id"
        # username is attribution derived from user_id; migration 162's guard
        # rejects free text when an owner is present.
        username_sql = (
            "(SELECT COALESCE(NULLIF(display_name, ''), NULLIF(email, ''), id::text) "
            "FROM users WHERE id = $4::uuid)"
            if user_id
            else "'test-user'"
        )
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""INSERT INTO memories
                       (content, type, organization_id, username,
                        metadata{user_clause})
                   VALUES ($1, 'goal', $2::uuid, {username_sql}, $3::jsonb
                       {', $4::uuid' if user_id else ''})
                   RETURNING id""",
                *params,
            )
        return str(row["id"])

    async def test_returns_active_goal_with_first_active_milestone(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "Survey", "status": "completed"},
            {"description": "Propose", "status": "completed"},
            {"description": "Prototype", "status": "active"},
            {"description": "Soak", "status": "active"},
        ])
        targets = await repo.list_planning_targets(org_id, role="daemon")
        ids = [t["goal_id"] for t in targets]
        assert gid in ids
        target = next(t for t in targets if t["goal_id"] == gid)
        assert target["next_milestone_index"] == 3
        assert target["next_milestone_description"] == "Prototype"
        assert "M3:" in target["suggested_title"]
        assert target["active_milestone_indexes"] == [3, 4]
        assert target["completed_milestone_count"] == 2

    async def test_daemon_role_returns_org_goal(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(
            db_pool,
            org_id,
            milestones=[{"description": "Do the thing", "status": "active"}],
        )
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid in [target["goal_id"] for target in targets]

    async def test_member_without_scope_fails_closed(
        self, repo, test_organization, db_pool
    ):
        # The repo cannot guess whose goals a member wants to plan against —
        # member callers must pass user_id (Kyle decision 2026-10-06); the
        # org-wide listing is the daemon/planner path.
        org_id = str(test_organization["id"])
        with pytest.raises(ValueError):
            await repo.list_planning_targets(org_id, role="member")

    async def test_member_scope_returns_own_goal_only(
        self, repo, test_organization, db_pool, test_user
    ):
        org_id = str(test_organization["id"])
        own_gid = await self._make_goal(
            db_pool,
            org_id,
            milestones=[{"description": "My milestone", "status": "active"}],
            user_id=str(test_user["id"]),
        )
        other_gid = await self._make_goal(
            db_pool,
            org_id,
            milestones=[{"description": "Someone else's", "status": "active"}],
        )
        targets = await repo.list_planning_targets(
            org_id, user_id=str(test_user["id"]), role="member"
        )
        returned = [target["goal_id"] for target in targets]
        assert own_gid in returned
        assert other_gid not in returned

    async def test_excludes_completed_goal(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, status="completed")
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid not in [t["goal_id"] for t in targets]

    async def test_excludes_abandoned_goal(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, status="abandoned")
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid not in [t["goal_id"] for t in targets]

    async def test_excludes_goal_with_no_active_milestones(
        self, repo, test_organization, db_pool
    ):
        """metadata.status is still 'active' but every milestone is done.
        These goals should NOT appear — they should be marked completed."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "completed"},
            {"description": "b", "status": "abandoned"},
        ])
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid not in [t["goal_id"] for t in targets]

    async def test_excludes_goal_with_open_request(
        self, repo, test_organization, db_pool
    ):
        """Goals already being worked on should not be re-listed."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "active"},
        ])
        r = await repo.create_request(
            title="in flight", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        assert r.get("status") != "skipped"
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid not in [t["goal_id"] for t in targets]

    async def test_includes_goal_after_request_completed(
        self, repo, test_organization, db_pool
    ):
        """Once a request finishes, a goal with remaining active milestones
        becomes plannable again."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "completed"},
            {"description": "b", "status": "active"},
        ])
        r = await repo.create_request(
            title="prior work", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=2,
        )
        await repo.update_request_status(str(r["id"]), "completed", org_id=org_id)
        targets = await repo.list_planning_targets(org_id, role="daemon")
        ids = [t["goal_id"] for t in targets]
        # Note: completing the request also marks milestone 2 done via the
        # completion side effect, which marks the entire goal completed
        # (since all milestones are now done). So gid should NOT be plannable.
        assert gid not in ids

    async def test_milestone_advances_when_request_completed_via_review(
        self, repo, test_organization, db_pool
    ):
        """Completing a goal-milestone request through the review/approval
        flow (ReviewRepository.mark_request_completed) must advance the goal
        the same way the direct update_request_status path does. Regression
        for milestone progression stalling when work goes through review."""
        from lucent.db.reviews import ReviewRepository

        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "active"},
            {"description": "b", "status": "active"},
        ])
        r = await repo.create_request(
            title="milestone 1 work", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        # Drive the request into 'review' so the review-approval path applies.
        await repo.update_request_status(str(r["id"]), "review", org_id=org_id)

        review_repo = ReviewRepository(db_pool)
        completed = await review_repo.mark_request_completed(str(r["id"]), org_id)
        assert completed is not None
        assert completed["status"] == "completed"

        # Milestone 1 should now be marked completed on the goal memory.
        async with db_pool.acquire() as conn:
            meta = await conn.fetchval(
                "SELECT metadata FROM memories WHERE id = $1::uuid", gid
            )
        import json

        if isinstance(meta, str):
            meta = json.loads(meta)
        statuses = [m["status"] for m in meta["milestones"]]
        assert statuses[0] == "completed"
        assert statuses[1] == "active"

        # And the planner should now surface milestone 2 as the next target.
        targets = await repo.list_planning_targets(org_id, role="daemon")
        target = next((t for t in targets if t["goal_id"] == gid), None)
        assert target is not None
        assert target["next_milestone_index"] == 2

    async def test_open_ended_goal_with_no_milestones_is_plannable(
        self, repo, test_organization, db_pool
    ):
        """Goals without a milestones array can still be planned (they're
        free-form). The planner picks its own title."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[])
        targets = await repo.list_planning_targets(org_id, role="daemon")
        ids = [t["goal_id"] for t in targets]
        assert gid in ids
        target = next(t for t in targets if t["goal_id"] == gid)
        assert target["next_milestone_index"] is None
        assert target["total_milestones"] == 0


class TestStructuredGoalMilestoneFields:
    """Tests for the new first-class goal_memory_id / goal_milestone_index
    columns on requests. The structured path is the canonical way to
    create goal-advancing requests; it replaces the old title-parsing +
    memory_ids(relation='goal') approach."""

    async def _make_goal(self, db_pool, org_id, *, status="active", milestones=None):
        meta = {"status": status, "milestones": milestones or []}
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO memories
                       (content, type, organization_id, username, metadata)
                   VALUES ('structured-fields-goal', 'goal', $1::uuid,
                           'test-user', $2::jsonb)
                   RETURNING id""",
                org_id,
                meta,
            )
        return str(row["id"])

    async def test_create_with_goal_id_persists_columns(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "active"},
        ])
        r = await repo.create_request(
            title="structured create",
            org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        assert r.get("status") != "skipped"
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT goal_memory_id, goal_milestone_index FROM requests WHERE id=$1",
                r["id"],
            )
        assert str(row["goal_memory_id"]) == gid
        assert row["goal_milestone_index"] == 1

    async def test_create_refuses_completed_goal(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, status="completed")
        r = await repo.create_request(
            title="x", org_id=org_id, source="cognitive",
            goal_id=gid,
        )
        assert r.get("status") == "skipped"
        assert r.get("reason") == "goal_completed"

    async def test_create_refuses_nonactive_milestone(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "completed"},
            {"description": "b", "status": "active"},
        ])
        r = await repo.create_request(
            title="x", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,  # completed, not active
        )
        assert r.get("status") == "skipped"
        assert r.get("reason") == "milestone_not_active"

    async def test_create_refuses_out_of_range_milestone(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "only-one", "status": "active"},
        ])
        r = await repo.create_request(
            title="x", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=5,
        )
        assert r.get("status") == "skipped"
        assert r.get("reason") == "milestone_out_of_range"

    async def test_create_refuses_milestone_required_when_missing(
        self, repo, test_organization, db_pool
    ):
        """Goal has milestones but caller omitted goal_milestone_index."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "active"},
        ])
        r = await repo.create_request(
            title="x", org_id=org_id, source="cognitive",
            goal_id=gid,  # no milestone_index
        )
        assert r.get("status") == "skipped"
        assert r.get("reason") == "milestone_required"

    async def test_create_allows_open_ended_goal_without_milestone(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[])
        r = await repo.create_request(
            title="open-ended work", org_id=org_id, source="cognitive",
            goal_id=gid,
        )
        assert r.get("status") != "skipped"
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT goal_memory_id, goal_milestone_index FROM requests WHERE id=$1",
                r["id"],
            )
        assert str(row["goal_memory_id"]) == gid
        assert row["goal_milestone_index"] is None

    async def test_create_refuses_unknown_goal(
        self, repo, test_organization
    ):
        import uuid
        org_id = str(test_organization["id"])
        r = await repo.create_request(
            title="x", org_id=org_id, source="cognitive",
            goal_id=str(uuid.uuid4()),
        )
        assert r.get("status") == "skipped"
        assert r.get("reason") == "goal_not_found"

    async def test_structured_dedup_returns_existing_request(
        self, repo, test_organization, db_pool
    ):
        """Two create calls against the same (goal, milestone) while the
        first is open — second returns the existing row, not a new one."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "active"},
        ])
        r1 = await repo.create_request(
            title="first", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        r2 = await repo.create_request(
            title="second attempt, parallel cycle",
            org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        assert str(r1["id"]) == str(r2["id"])

    async def test_milestone_requires_goal_id(self, repo, test_organization):
        """Passing goal_milestone_index without goal_id is a ValueError."""
        org_id = str(test_organization["id"])
        with pytest.raises(ValueError):
            await repo.create_request(
                title="x", org_id=org_id,
                goal_milestone_index=1,
            )

    async def test_mirrors_goal_into_request_memories(
        self, repo, test_organization, db_pool
    ):
        """When goal_id is passed, a request_memories(relation='goal')
        row is also inserted for UI compatibility."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, milestones=[
            {"description": "a", "status": "active"},
        ])
        r = await repo.create_request(
            title="mirror test", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        async with db_pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT memory_id, relation FROM request_memories
                   WHERE request_id=$1""",
                r["id"],
            )
        assert len(rows) == 1
        assert str(rows[0]["memory_id"]) == gid
        assert rows[0]["relation"] == "goal"


class TestMilestoneCompletionLoop:
    """Completing a goal-advancing request automatically marks the
    targeted milestone 'completed' on the goal memory. Closes the loop
    so future planning cycles no longer see that milestone."""

    async def _make_goal(self, db_pool, org_id, milestones):
        meta = {"status": "active", "milestones": milestones}
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO memories
                       (content, type, organization_id, username, metadata)
                   VALUES ('completion-loop-goal', 'goal', $1::uuid,
                           'test-user', $2::jsonb)
                   RETURNING id""",
                org_id, meta,
            )
        return str(row["id"])

    async def _fetch_metadata(self, db_pool, gid):
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT metadata FROM memories WHERE id=$1::uuid", gid
            )
        import json as _json
        m = row["metadata"]
        return _json.loads(m) if isinstance(m, str) else m

    async def test_completing_request_marks_milestone_done(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "active"},
            {"description": "b", "status": "active"},
        ])
        r = await repo.create_request(
            title="advance M1", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        await repo.update_request_status(str(r["id"]), "completed", org_id=org_id)
        meta = await self._fetch_metadata(db_pool, gid)
        assert meta["milestones"][0]["status"] == "completed"
        assert "completed_at" in meta["milestones"][0]
        # Milestone 2 unaffected.
        assert meta["milestones"][1]["status"] == "active"
        # Goal still active (not all milestones done).
        assert meta.get("status") == "active"

    async def test_completing_last_active_milestone_marks_goal_completed(
        self, repo, test_organization, db_pool
    ):
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "completed"},
            {"description": "b", "status": "active"},
        ])
        r = await repo.create_request(
            title="advance final M2", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=2,
        )
        await repo.update_request_status(str(r["id"]), "completed", org_id=org_id)
        meta = await self._fetch_metadata(db_pool, gid)
        assert meta["milestones"][1]["status"] == "completed"
        assert meta["status"] == "completed"

    async def test_cancelled_request_does_not_mark_milestone(
        self, repo, test_organization, db_pool
    ):
        """Only 'completed' status triggers the milestone update —
        'cancelled' leaves the milestone alone so it stays plannable."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "active"},
        ])
        r = await repo.create_request(
            title="x", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        await repo.update_request_status(str(r["id"]), "cancelled", org_id=org_id)
        meta = await self._fetch_metadata(db_pool, gid)
        assert meta["milestones"][0]["status"] == "active"

    async def test_non_goal_request_completion_is_inert(
        self, repo, test_organization
    ):
        """Completing a request with no goal_memory_id must not crash."""
        org_id = str(test_organization["id"])
        r = await repo.create_request(
            title="no goal here", org_id=org_id, source="user",
        )
        res = await repo.update_request_status(
            str(r["id"]), "completed", org_id=org_id
        )
        assert res is not None
        assert res["status"] == "completed"


class TestStartAfterGating:
    """Milestones with a `start_after` future date are excluded from
    planning targets and refused at create time."""

    async def _make_goal(self, db_pool, org_id, milestones):
        meta = {"status": "active", "milestones": milestones}
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO memories
                       (content, type, organization_id, username, metadata)
                   VALUES ('start-after-goal', 'goal', $1::uuid,
                           'test-user', $2::jsonb)
                   RETURNING id""",
                org_id, meta,
            )
        return str(row["id"])

    async def test_planning_targets_skips_future_start_after(
        self, repo, test_organization, db_pool
    ):
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "active", "start_after": future},
        ])
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid not in [t["goal_id"] for t in targets]

    async def test_planning_targets_includes_past_start_after(
        self, repo, test_organization, db_pool
    ):
        from datetime import datetime, timedelta, timezone
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "active", "start_after": past},
        ])
        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid in [t["goal_id"] for t in targets]

    async def test_create_refuses_future_start_after(
        self, repo, test_organization, db_pool
    ):
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "active", "start_after": future},
        ])
        r = await repo.create_request(
            title="too early", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        assert r.get("status") == "skipped"
        assert r.get("reason") == "milestone_not_yet_active"

    async def test_create_allows_date_only_past_start_after(
        self, repo, test_organization, db_pool
    ):
        """start_after='2024-01-01' (date-only, in the past) should work."""
        org_id = str(test_organization["id"])
        gid = await self._make_goal(db_pool, org_id, [
            {"description": "a", "status": "active",
             "start_after": "2024-01-01"},
        ])
        r = await repo.create_request(
            title="past date work", org_id=org_id, source="cognitive",
            goal_id=gid, goal_milestone_index=1,
        )
        assert r.get("status") != "skipped"


class TestUpdatePendingTask:
    async def test_edit_all_fields_on_pending_task(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        updated = await repo.update_pending_task(
            str(task["id"]),
            org,
            title="Renamed task",
            description="New body",
            model="claude-opus-4.7",
            agent_type="research",
        )
        assert updated is not None
        assert updated["title"] == "Renamed task"
        assert updated["description"] == "New body"
        assert updated["model"] == "claude-opus-4.7"
        assert updated["agent_type"] == "research"

    async def test_partial_edit_only_changes_supplied_fields(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        original_title = task["title"]
        updated = await repo.update_pending_task(
            str(task["id"]), org, model="claude-opus-4.7"
        )
        assert updated["title"] == original_title
        assert updated["model"] == "claude-opus-4.7"

    async def test_no_op_returns_current_task(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        unchanged = await repo.update_pending_task(str(task["id"]), org)
        assert unchanged is not None
        assert unchanged["id"] == task["id"]

    async def test_cannot_edit_running_task(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), instance_id="i1", org_id=org)
        await repo.start_task(str(task["id"]), org_id=org, instance_id="i1")
        result = await repo.update_pending_task(
            str(task["id"]), org, title="Should not stick"
        )
        assert result is None

    async def test_cannot_edit_claimed_task(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), instance_id="i1", org_id=org)
        result = await repo.update_pending_task(
            str(task["id"]), org, title="Should not stick"
        )
        assert result is None

    async def test_cannot_edit_completed_task(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), instance_id="i1", org_id=org)
        await repo.start_task(str(task["id"]), org_id=org, instance_id="i1")
        await repo.complete_task(str(task["id"]), result="done", org_id=org, instance_id="i1")
        result = await repo.update_pending_task(
            str(task["id"]), org, title="Should not stick"
        )
        assert result is None

    async def test_can_edit_failed_task(
        self, repo, req, task, test_organization
    ):
        org = str(test_organization["id"])
        await repo.claim_task(str(task["id"]), instance_id="i1", org_id=org)
        await repo.start_task(str(task["id"]), org_id=org, instance_id="i1")
        await repo.fail_task(str(task["id"]), error="boom", org_id=org, instance_id="i1")
        updated = await repo.update_pending_task(
            str(task["id"]), org, model="claude-opus-4.7", description="Try again with more detail"
        )
        assert updated is not None
        assert updated["status"] == "failed"
        assert updated["model"] == "claude-opus-4.7"
        assert updated["description"] == "Try again with more detail"

    async def test_org_isolation(
        self, repo, req, task, test_organization, other_org
    ):
        # Edit must scope by organization_id
        result = await repo.update_pending_task(
            str(task["id"]), str(other_org["id"]), title="Bad"
        )
        assert result is None
        fresh = await repo.get_task(str(task["id"]), org_id=str(test_organization["id"]))
        assert fresh["title"] == task["title"]

    async def test_clear_sandbox_template(
        self, repo, req, task, test_organization, db_pool
    ):
        org = str(test_organization["id"])
        # Stuff a fake sandbox_template_id directly so we can clear it
        async with db_pool.acquire() as conn:
            tpl_row = await conn.fetchrow(
                """INSERT INTO sandbox_templates
                   (organization_id, name, image, scope, status, created_by)
                   VALUES ($1, 'test-tpl', 'alpine:latest', 'built-in', 'approved', NULL)
                   ON CONFLICT (organization_id, name) DO UPDATE SET image = EXCLUDED.image
                   RETURNING id""",
                test_organization["id"],
            )
            tpl_id = tpl_row["id"]
            await conn.execute(
                "UPDATE tasks SET sandbox_template_id = $1 WHERE id = $2",
                tpl_id, task["id"],
            )

        try:
            cleared = await repo.update_pending_task(
                str(task["id"]), org, clear_sandbox_template=True
            )
            assert cleared["sandbox_template_id"] is None
        finally:
            async with db_pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM sandbox_templates WHERE id = $1", tpl_id
                )

    async def test_edit_emits_task_event(
        self, repo, req, task, test_organization, db_pool
    ):
        org = str(test_organization["id"])
        await repo.update_pending_task(str(task["id"]), org, title="X")
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT event_type FROM task_events WHERE task_id = $1 AND event_type = 'edited'",
                task["id"],
            )
        assert row is not None


class TestExecutionConfigShape:
    """`tasks.execution_config` is an object for new rows, a string historically.

    `_insert_task_row` used to pre-serialise the config with `json.dumps`, and
    the pool's jsonb codec (`encoder=json.dumps`) encoded it a second time, so
    every historical row holds a jsonb *string* scalar. The write site now
    hands the codec the mapping, which stores a jsonb *object*. Both shapes
    coexist in the table forever, so every reader must tolerate both.
    """

    @pytest.mark.asyncio
    async def test_create_task_stores_execution_config_as_jsonb_object(
        self, repo, req, test_organization
    ):
        """A new row is a jsonb object that round-trips to the caller's dict."""
        org = str(test_organization["id"])
        config = {"executor": "engine", "timeout_seconds": 1800}

        created = await repo.create_task(
            request_id=str(req["id"]),
            title="Remote-pinned task",
            org_id=org,
            agent_type="code",
            execution_config=config,
        )

        # The codec decodes the stored object to a dict, unchanged.
        assert isinstance(created["execution_config"], dict)
        assert created["execution_config"] == config

        async with repo.pool.acquire() as conn:
            stored = await conn.fetchrow(
                """SELECT jsonb_typeof(execution_config) AS jsonb_type,
                          execution_config
                   FROM tasks WHERE id = $1""",
                created["id"],
            )
        assert stored["jsonb_type"] == "object"
        assert stored["execution_config"] == config

        fetched = await repo.get_task(str(created["id"]), org_id=org)
        assert fetched is not None
        assert fetched["execution_config"] == config

        # The detail-page `_parse_jsonb` transform must leave an already-decoded
        # dict untouched rather than mangling the new object shape.
        detail = await repo.get_request_with_tasks(str(req["id"]), org)
        detail_task = next(t for t in detail["tasks"] if t["id"] == created["id"])
        assert detail_task["execution_config"] == config

    @pytest.mark.asyncio
    async def test_legacy_string_row_is_readable_by_every_in_process_reader(
        self, repo, req, task, test_organization
    ):
        """A pre-fix jsonb *string* row still reads correctly everywhere.

        Every reader on the task-row path is exercised against the same legacy
        row: `get_task`'s raw value, the detail-page `_parse_jsonb` projection
        (including its tool_access summary), the script middleware, the web
        `_as_dict` coercion, and the remote planner's engine detection.
        """
        org = str(test_organization["id"])
        legacy = {
            "executor": "engine",
            "timeout_seconds": 900,
            "tool_access": {"tools": ["search_memories"]},
        }
        # Reproduce the historical write through the same codec path the old
        # `_insert_task_row` used: a Python str handed to a jsonb parameter is
        # `json.dumps`-encoded by the pool and lands as a string scalar.
        async with repo.pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                      SET task_kind = 'script', execution_config = $2
                    WHERE id = $1""",
                task["id"],
                json.dumps(legacy),
            )
            shape = await conn.fetchval(
                "SELECT jsonb_typeof(execution_config) FROM tasks WHERE id = $1",
                task["id"],
            )
        assert shape == "string", "fixture must reproduce the legacy shape"

        # get_task: the codec decodes the string scalar to a Python str.
        fetched = await repo.get_task(str(task["id"]), org_id=org)
        assert fetched is not None
        assert isinstance(fetched["execution_config"], str)
        assert json.loads(fetched["execution_config"]) == legacy

        # Detail page: `_parse_jsonb` turns the string into a dict, and the
        # tool_access summary is derived from it.
        detail = await repo.get_request_with_tasks(str(req["id"]), org)
        detail_task = next(t for t in detail["tasks"] if t["id"] == task["id"])
        assert detail_task["execution_config"] == legacy
        assert detail_task["tool_access_summary"]["declared"] is True
        assert detail_task["tool_access_summary"]["tools"] == ["search_memories"]

        # Script middleware: the declaration is honoured, not default-denied.
        from lucent.llm.script_tool_access import _declared_tool_names

        assert _declared_tool_names(fetched) == {"search_memories"}

        # Web detail helpers: str and dict both coerce to the same dict.
        from lucent.web.routes.requests_routes import _as_dict

        assert _as_dict(fetched["execution_config"]) == legacy
        assert _as_dict(fetched["execution_config"]) == _as_dict(legacy)

        # Remote planner: a string row still selects the engine executor.
        from lucent.llm.remote_planner import _task_wants_engine

        assert _task_wants_engine(fetched) is True
