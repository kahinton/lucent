"""The cognitive-planning gate must decide ``has_work`` correctly at both poles.

Pole A — false negative. A rejection-only owner (zero plannable goals, one
request in ``rejection_processing``) is real work: the request stays there
until the rejection loop clears it. The predicate must say so, and the gate
action must report the observed count instead of an unconditional ``-1``.

Pole B — false positive. ``list_planning_targets`` used to dedup on the exact
``(goal_memory_id, goal_milestone_index)`` pair. The gate is offered the
goal by its FIRST active milestone, so an open request filed against a
different active milestone (the live case: M6) never covered M1, and the
same already-planned goal was re-picked every cycle, opening a full model
session on data that was not plannable. Coverage is now goal-level across
active milestones; a whole-goal (NULL index) request still covers only a
goal with no milestones.

Scratch database only: ``tests/conftest.py::db_pool`` (port 5434).
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from lucent.builtin_workflows import _COGNITIVE_PLANNING_GATE_SCRIPT
from lucent.db.requests import RequestRepository
from lucent.db.schedules import ScheduleRepository


@pytest_asyncio.fixture
async def repo(db_pool):
    return RequestRepository(db_pool)


@pytest_asyncio.fixture
async def schedules(db_pool):
    return ScheduleRepository(db_pool)


@pytest.fixture(scope="module")
def gate_ns():
    """The embedded gate script, compiled — its decision helpers are testable."""
    namespace: dict = {}
    exec(
        compile(
            _COGNITIVE_PLANNING_GATE_SCRIPT,
            "cognitive_planning_gate_script",
            "exec",
        ),
        namespace,
    )
    return namespace


@pytest_asyncio.fixture(autouse=True)
async def _purge_goal_linked_requests(db_pool, clean_test_data):
    """Drop this module's goal-linked requests before conftest drops memories.

    ``tests/conftest.py`` deletes memories before requests; the
    ``requests.goal_memory_id`` FK is ON DELETE SET NULL while
    ``goal_milestone_index`` must then also be null, so a surviving row trips
    ``requests_goal_milestone_requires_goal``. Depending on
    ``clean_test_data`` makes this fixture tear down first. Pre-existing
    cleanup gap — worked around here, not edited.
    """
    yield
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM tasks WHERE request_id IN "
            "(SELECT id FROM requests WHERE title LIKE 'two-poles%')"
        )
        await conn.execute(
            "DELETE FROM requests WHERE title LIKE 'two-poles%'"
        )


async def _make_goal(db_pool, org_id, user_id, milestones, *, status="active"):
    import json

    metadata = {"status": status, "milestones": milestones}
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO memories
                   (content, type, organization_id, username, user_id, metadata)
               VALUES ($1, 'goal', $2::uuid,
                       (SELECT COALESCE(NULLIF(display_name, ''), NULLIF(email, ''),
                                       id::text)
                        FROM users WHERE id = $3::uuid),
                       $3::uuid, $4::jsonb)
               RETURNING id""",
            "two-poles gate test goal",
            org_id,
            user_id,
            json.dumps(metadata),
        )
    return str(row["id"])


async def _insert_rejection(db_pool, org_id, user_id):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO requests (
                   title, description, source, status,
                   organization_id, created_by, approval_status, approved_at
               )
               VALUES ('two-poles rejected work', 'rejection leg',
                       'user', 'rejection_processing', $1::uuid, $2::uuid,
                       'approved', now())
               RETURNING id""",
            org_id,
            user_id,
        )
    return str(row["id"])


class TestPoleAFalseNegative:
    async def test_rejection_only_owner_has_work(
        self, schedules, db_pool, test_organization, test_user
    ):
        org_id = str(test_organization["id"])
        user_id = str(test_user["id"])
        await _insert_rejection(db_pool, org_id, user_id)

        assert (
            await schedules.cognitive_planning_has_work(
                org_id, user_id=user_id
            )
            is True
        )

    async def test_zero_targets_and_zero_rejections_is_still_no_work(
        self, schedules, gate_ns, test_organization, test_user
    ):
        org_id = str(test_organization["id"])
        user_id = str(test_user["id"])

        assert (
            await schedules.cognitive_planning_has_work(
                org_id, user_id=user_id
            )
            is False
        )
        output = gate_ns["_success_output"]([], 0)
        assert output["has_work"] is False
        assert output["rejection_processing_count"] == 0

    async def test_one_active_goal_without_rejection_is_work(
        self, schedules, db_pool, test_organization, test_user
    ):
        org_id = str(test_organization["id"])
        user_id = str(test_user["id"])
        await _make_goal(
            db_pool,
            org_id,
            user_id,
            [{"description": "Only milestone", "status": "active"}],
        )

        assert (
            await schedules.cognitive_planning_has_work(
                org_id, user_id=user_id
            )
            is True
        )

    def test_gate_acts_on_and_reports_the_observed_rejection_count(self, gate_ns):
        """One rejected request is work, and the count is the real number.

        Failing-first on the old script: it took no count, hard-coded ``-1``
        and always described rejection_processing as "not observed".
        """
        output = gate_ns["_success_output"]([], 1)
        assert output["has_work"] is True
        assert output["rejection_processing_count"] == 1
        assert "not observed" not in output["note"].lower()


class TestPoleBFalsePositive:
    async def test_next_milestone_pending_approval_request_covers_goal(
        self, repo, schedules, db_pool, test_organization, test_user
    ):
        org_id = str(test_organization["id"])
        user_id = str(test_user["id"])
        goal_id = await _make_goal(
            db_pool,
            org_id,
            user_id,
            [
                {"description": "Next up", "status": "active"},
                {"description": "Done already", "status": "completed"},
            ],
        )

        req = await repo.create_request(
            title="two-poles already planned M1",
            org_id=org_id,
            created_by=user_id,
            source="cognitive",
            goal_id=goal_id,
            goal_milestone_index=1,
            force_pending_approval=True,
        )
        assert req.get("status") != "skipped", req
        assert req["approval_status"] == "pending_approval"

        targets = await repo.list_planning_targets(
            org_id, user_id=user_id, role="daemon"
        )
        assert goal_id not in [t["goal_id"] for t in targets]
        assert (
            await schedules.cognitive_planning_has_work(
                org_id, user_id=user_id
            )
            is False
        )

    async def test_request_on_a_later_active_milestone_covers_the_goal(
        self, repo, schedules, db_pool, test_organization, test_user
    ):
        """The per-milestone gap: gate offers M1, the request covers M6.

        Failing-first on the old pair-match: ``(goal, 1)`` was compared to the
        request's ``(goal, 6)``, found no match, and the same goal was offered
        again every cycle.
        """
        org_id = str(test_organization["id"])
        user_id = str(test_user["id"])
        goal_id = await _make_goal(
            db_pool,
            org_id,
            user_id,
            [
                {"description": "M1", "status": "active"},
                {"description": "M2", "status": "completed"},
                {"description": "M3", "status": "completed"},
                {"description": "M4", "status": "completed"},
                {"description": "M5", "status": "completed"},
                {"description": "M6 in flight", "status": "active"},
            ],
        )

        req = await repo.create_request(
            title="two-poles already planned M6",
            org_id=org_id,
            created_by=user_id,
            source="cognitive",
            goal_id=goal_id,
            goal_milestone_index=6,
            force_pending_approval=True,
        )
        assert req.get("status") != "skipped", req
        assert req["approval_status"] == "pending_approval"

        targets = await repo.list_planning_targets(
            org_id, user_id=user_id, role="daemon"
        )
        assert goal_id not in [t["goal_id"] for t in targets]
        assert (
            await schedules.cognitive_planning_has_work(
                org_id, user_id=user_id
            )
            is False
        )
