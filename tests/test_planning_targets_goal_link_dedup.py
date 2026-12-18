"""Regression tests: a late goal link must make the request in-flight.

`link_request_memory(relation='goal')` used to write only to
`request_memories`, while `list_planning_targets` dedups on the structured
`requests.goal_memory_id` / `goal_milestone_index` columns. A request created
without `goal_id` (REST API, daemon HTTP client, MCP tools that omit goal_id)
and linked to its goal afterwards therefore left the goal looking unplanned,
so the planner started duplicate work on every cognitive cycle.
"""

import pytest
import pytest_asyncio

from lucent.db.requests import RequestRepository


@pytest_asyncio.fixture
async def repo(db_pool):
    return RequestRepository(db_pool)


async def _make_goal(
    db_pool,
    org_id,
    *,
    status="active",
    milestones=None,
    content="goal-link-dedup-test",
    username="test-user",
):
    meta = {"status": status, "milestones": milestones or []}
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO memories
                   (content, type, organization_id, username, metadata)
               VALUES ($1, 'goal', $2::uuid, $3, $4::jsonb)
               RETURNING id""",
            content,
            org_id,
            username,
            meta,
        )
    return str(row["id"])


class TestLateGoalLinkPlanningDedup:
    async def test_goal_link_makes_request_in_flight_for_planner(
        self, repo, test_organization, db_pool
    ):
        """The failing case: create without goal_id, then link the goal.

        `list_planning_targets` must not hand the planner a whole-goal goal
        that already has an open request linked to it. A late link carries a
        NULL milestone index ("advances the whole goal"), so this is the
        key it blocks. A milestoned goal is a different key — an open
        whole-goal request does not hide its per-milestone work (see
        ``test_whole_goal_request_does_not_hide_per_milestone_work``).
        """
        org_id = str(test_organization["id"])
        gid = await _make_goal(db_pool, org_id)

        req = await repo.create_request(
            title="Late-linked work", org_id=org_id, source="cognitive",
        )
        # Created without the structured goal field.
        assert req.get("goal_memory_id") is None

        link = await repo.link_request_memory(
            str(req["id"]), gid, "goal", org_id=org_id,
        )
        assert isinstance(link, dict)
        assert "duplicate_of" not in link

        # The structured field must mirror the link, with a NULL milestone
        # index ("advances the whole goal" — migration 068's conservative
        # meaning).
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT goal_memory_id, goal_milestone_index FROM requests "
                "WHERE id = $1::uuid",
                req["id"],
            )
        assert str(row["goal_memory_id"]) == gid
        assert row["goal_milestone_index"] is None

        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid not in [t["goal_id"] for t in targets]

    @pytest.mark.parametrize("terminal_status", ["completed", "cancelled"])
    async def test_goal_returns_once_linked_request_finishes(
        self, repo, test_organization, db_pool, terminal_status
    ):
        """Dedup must not over-block: terminal work frees the goal again."""
        org_id = str(test_organization["id"])
        gid = await _make_goal(db_pool, org_id)

        req = await repo.create_request(
            title="Late-linked work", org_id=org_id, source="cognitive",
        )
        await repo.link_request_memory(
            str(req["id"]), gid, "goal", org_id=org_id,
        )
        assert gid not in [
            t["goal_id"]
            for t in await repo.list_planning_targets(org_id, role="daemon")
        ]

        await repo.update_request_status(
            str(req["id"]), terminal_status, org_id=org_id,
        )

        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid in [t["goal_id"] for t in targets]

    async def test_whole_goal_request_does_not_hide_per_milestone_work(
        self, repo, test_organization, db_pool
    ):
        """A NULL milestone index means "advances the whole goal" and
        matches only NULL, so an open whole-goal request must NOT hide the
        per-milestone candidate the planner would otherwise pick.

        NOTE: this assertion used to pin the opposite (widened) rule — the
        `OR goal_milestone_index IS NULL` clause that let one whole-goal
        request block every milestone of the goal. It was inverted with the
        planner fix at ``list_planning_targets``.
        """
        org_id = str(test_organization["id"])
        gid = await _make_goal(
            db_pool,
            org_id,
            milestones=[
                {"description": "First", "status": "active"},
                {"description": "Second", "status": "active"},
            ],
        )

        req = await repo.create_request(
            title="Whole-goal work", org_id=org_id, source="cognitive",
        )
        await repo.link_request_memory(
            str(req["id"]), gid, "goal", org_id=org_id,
        )

        async with db_pool.acquire() as conn:
            milestone_idx = await conn.fetchval(
                "SELECT goal_milestone_index FROM requests WHERE id = $1::uuid",
                req["id"],
            )
        assert milestone_idx is None

        targets = await repo.list_planning_targets(org_id, role="daemon")
        offered = {t["goal_id"]: t for t in targets}
        assert gid in offered
        assert offered[gid]["next_milestone_index"] == 1

        # A whole-goal (NULL milestone) request matches only NULL. The
        # structured create path must therefore ALLOW milestone 1 on the
        # same goal — NULL no longer widens to "every milestone".
        m1 = await repo.create_request(
            title="Milestone 1 attempt",
            org_id=org_id,
            source="cognitive",
            goal_id=gid,
            goal_milestone_index=1,
        )
        assert m1.get("status") != "skipped", m1
        assert str(m1["id"]) != str(req["id"])

    @pytest.mark.parametrize("relation", ["context", "reference"])
    async def test_non_goal_relation_does_not_block_goal(
        self, repo, test_organization, db_pool, relation
    ):
        """Only relation='goal' may make a request look goal-blocking."""
        org_id = str(test_organization["id"])
        gid = await _make_goal(
            db_pool,
            org_id,
            milestones=[{"description": "Ship it", "status": "active"}],
        )

        req = await repo.create_request(
            title="Context-only work", org_id=org_id, source="cognitive",
        )
        link = await repo.link_request_memory(
            str(req["id"]), gid, relation, org_id=org_id,
        )
        assert isinstance(link, dict)

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT goal_memory_id, goal_milestone_index FROM requests "
                "WHERE id = $1::uuid",
                req["id"],
            )
        assert row["goal_memory_id"] is None
        assert row["goal_milestone_index"] is None

        targets = await repo.list_planning_targets(org_id, role="daemon")
        assert gid in [t["goal_id"] for t in targets]
