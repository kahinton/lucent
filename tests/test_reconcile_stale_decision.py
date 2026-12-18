"""Regression tests: a served review decision must not be replayed.

The stuck-review reconciler applies a review task's recorded decision when the
request is sitting in `review` with nothing dispatchable. The decision only
speaks for the outputs that existed when the review finished. If the rework it
asked for was dispatched *and has since completed*, re-applying the verdict
discards that improved output and re-opens the task — the observed loop:
review → needs_rework → review, with the finished rework thrown away each
sweep.

Shape of the bug being fixed:

    T0        work task completes, request → review
    T         review task completes with NEEDS_REWORK naming the work task
    T+1       the live path applies it: work requeued, rework dispatched
    T+10min   the rework completes, request → review again
    T+11min   reconciliation re-applies the T verdict and reopens the work

The positive control keeps the crash-mid-transition case intact: a decision
recorded but never applied, with no later task completion, must still replay.
"""

import asyncio
from uuid import uuid4

import pytest_asyncio

from lucent.constants import (
    REQUEST_STATUS_IN_PROGRESS,
    REQUEST_STATUS_REVIEW,
)
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.requests import RequestRepository

# ---------------------------------------------------------------------------
# Helpers (mirrors tests/test_review_lifecycle.py)
# ---------------------------------------------------------------------------


async def _make_request(repo, org_id, **kwargs):
    defaults = dict(title=f"Stale-decision {uuid4().hex[:6]}", org_id=org_id)
    if "created_by" not in kwargs and hasattr(repo, "test_user_id"):
        defaults["created_by"] = repo.test_user_id
    defaults.update(kwargs)
    return await repo.create_request(**defaults)


async def _make_task(repo, request_id, org_id, **kwargs):
    defaults = dict(request_id=request_id, title="Test task", org_id=org_id)
    defaults.update(kwargs)
    return await repo.create_task(**defaults)


async def _complete_task_flow(repo, task, result="Done"):
    tid = str(task["id"])
    org_id = str(task["organization_id"])
    await repo.claim_task(tid, "test-inst", org_id=org_id)
    return await repo.complete_task(tid, result, org_id=org_id)


REWORK_VERDICT = (
    "REQUEST_REVIEW_DECISION: NEEDS_REWORK\n"
    "TASK_IDS_TO_REWORK: {task_id}\n"
    "FEEDBACK: missing the deliverable\n"
    "MEMORIES_UPDATED: none\n"
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sd_prefix(db_pool, delete_test_organizations):
    test_id = str(uuid4())[:8]
    prefix = f"test_sd_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
        await delete_test_organizations(conn, [f"{prefix}%"])


@pytest_asyncio.fixture
async def sd_org(db_pool, sd_prefix):
    repo = OrganizationRepository(db_pool)
    return await repo.create(name=f"{sd_prefix}org")


@pytest_asyncio.fixture
async def sd_user(db_pool, sd_org, sd_prefix):
    repo = UserRepository(db_pool)
    return await repo.create(
        external_id=f"{sd_prefix}user",
        provider="local",
        organization_id=sd_org["id"],
        email=f"{sd_prefix}user@test.com",
        display_name=f"{sd_prefix}User",
    )


@pytest_asyncio.fixture
def repo(db_pool, sd_user):
    request_repo = RequestRepository(db_pool)
    request_repo.test_user_id = str(sd_user["id"])
    return request_repo


@pytest_asyncio.fixture
def org_id(sd_org, sd_user):
    return str(sd_org["id"])


async def _record_rework_verdict(repo, org_id, rid, work):
    """Complete a review task that asks for rework on ``work``."""
    review_task = await _make_task(
        repo, rid, org_id, title="Post-completion review", sequence_order=10000000
    )
    await repo.claim_task(str(review_task["id"]), "test-inst", org_id=org_id)
    await repo.complete_task(
        str(review_task["id"]),
        REWORK_VERDICT.format(task_id=work["id"]),
        org_id=org_id,
    )
    return review_task


# ---------------------------------------------------------------------------
# Regression: the decision has already been served
# ---------------------------------------------------------------------------


class TestServedDecisionIsNotReplayed:
    async def test_completed_rework_is_not_reopened_by_stale_decision(
        self, repo, org_id
    ):
        """A verdict whose rework already ran must not reopen the task again.

        Failing first: without the staleness guard the reconciler re-applies the
        recorded NEEDS_REWORK and re-queues ``work``, discarding the improved
        output the rework produced.
        """
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        work = await _make_task(repo, rid, org_id, title="Work")
        await _complete_task_flow(repo, work)
        assert (await repo.get_request(rid, org_id))["status"] == REQUEST_STATUS_REVIEW

        review_task = await _record_rework_verdict(repo, org_id, rid, work)

        # The live review path applied the verdict: the work was requeued.
        reopened = await repo.requeue_completed_task_for_rework(
            str(work["id"]), "missing the deliverable", org_id=org_id
        )
        assert reopened is not None

        # The rework then ran and completed, after the verdict was recorded.
        await asyncio.sleep(0.05)
        requeued_task = await repo.get_task(str(work["id"]), org_id=org_id)
        await _complete_task_flow(repo, requeued_task, result="improved output")
        before = await repo.get_request(rid, org_id)
        assert before["status"] == REQUEST_STATUS_REVIEW

        await repo.reconcile_request_statuses(org_id=org_id)

        # The improved output survives and the task is NOT re-opened.
        after_work = await repo.get_task(str(work["id"]), org_id=org_id)
        assert after_work["status"] == "completed", (
            "a decision whose rework already completed must not reopen the task"
        )
        assert after_work["result"] == "improved output"

        events = await repo.list_task_events(str(review_task["id"]), org_id=org_id)
        assert not any(
            e["event_type"] == "request_review_needs_rework"
            for e in events["items"]
        ), "the served decision must not be re-applied"
        assert any(
            e["event_type"] == "request_review_superseded"
            for e in events["items"]
        ), "the need for a fresh review must be recorded"

        # Re-running the sweep must not stack markers or reopen anything.
        await repo.reconcile_request_statuses(org_id=org_id)
        events_again = await repo.list_task_events(
            str(review_task["id"]), org_id=org_id
        )
        assert (
            len(
                [
                    e
                    for e in events_again["items"]
                    if e["event_type"] == "request_review_superseded"
                ]
            )
            == 1
        )
        assert (
            await repo.get_task(str(work["id"]), org_id=org_id)
        )["status"] == "completed"

    async def test_stale_approved_decision_does_not_complete_the_request(
        self, repo, org_id
    ):
        """An APPROVED verdict also speaks only for the outputs it reviewed."""
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        work = await _make_task(repo, rid, org_id, title="Work")
        await _complete_task_flow(repo, work)

        review_task = await _make_task(
            repo,
            rid,
            org_id,
            title="Post-completion review",
            sequence_order=10000000,
        )
        await repo.claim_task(str(review_task["id"]), "test-inst", org_id=org_id)
        await repo.complete_task(
            str(review_task["id"]),
            "REQUEST_REVIEW_DECISION: APPROVED\nMEMORIES_UPDATED: none\n",
            org_id=org_id,
        )

        await asyncio.sleep(0.05)
        # A task written after the approval exists — the approval is spent.
        await self._complete_extra_task(repo, rid, org_id)
        await repo.update_request_status(rid, "review", org_id=org_id)

        await repo.reconcile_request_statuses(org_id=org_id)

        after = await repo.get_request(rid, org_id)
        assert after["status"] == REQUEST_STATUS_REVIEW, (
            "a verdict recorded before later completed work must not be applied"
        )
        events = await repo.list_task_events(str(review_task["id"]), org_id=org_id)
        assert not any(
            e["event_type"] == "request_review_approved" for e in events["items"]
        )

    @staticmethod
    async def _complete_extra_task(repo, rid, org_id):
        extra = await _make_task(repo, rid, org_id, title="Late work", sequence_order=2)
        await _complete_task_flow(repo, extra)
        return extra


# ---------------------------------------------------------------------------
# Positive control: the crash-mid-transition case must not regress
# ---------------------------------------------------------------------------


class TestUnservedDecisionStillReplays:
    async def test_crash_mid_transition_still_replays_the_decision(
        self, repo, org_id
    ):
        """Decision recorded, transition never applied, no later completion.

        This is the case the reconciler exists for. Adding the staleness guard
        must not stop it from reopening the named task.
        """
        req = await _make_request(repo, org_id)
        rid = str(req["id"])
        work = await _make_task(repo, rid, org_id, title="Work")
        await _complete_task_flow(repo, work)
        assert (await repo.get_request(rid, org_id))["status"] == REQUEST_STATUS_REVIEW

        review_task = await _record_rework_verdict(repo, org_id, rid, work)
        # The decision never landed on the request row.
        await repo.update_request_status(rid, "review", org_id=org_id)

        await repo.reconcile_request_statuses(org_id=org_id)

        reopened = await repo.get_task(str(work["id"]), org_id=org_id)
        assert reopened["status"] == "pending"
        assert reopened["result"] is None

        after = await repo.get_request(rid, org_id)
        assert after["status"] == REQUEST_STATUS_IN_PROGRESS

        events = await repo.list_task_events(str(review_task["id"]), org_id=org_id)
        reconciled = [
            e
            for e in events["items"]
            if e["event_type"] == "request_review_needs_rework"
            and (e["metadata"] or {}).get("reconciled") is True
        ]
        assert reconciled, "the crash-mid-transition replay must still happen"
        assert str(work["id"]) in (reconciled[0]["metadata"] or {}).get(
            "requeued_task_ids", []
        )
