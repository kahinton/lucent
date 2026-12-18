"""Regression tests for the (goal, milestone) duplicate guard — both directions.

The bug being pinned: the late-link guard in
``RequestRepository.link_request_memory`` read ``request_memories`` (a memory
LINK, which has no milestone column), so an open request on milestone 1
refused an unrelated request on milestone 6 of the same goal. The create-time
dedup widened a NULL milestone to "matches every milestone", which over-blocked
in the same way.

The rule now: ``(goal_memory_id, goal_milestone_index)`` is the duplicate key.
Same pair with another OPEN request → refuse (non-destructively, as
``status='skipped'``). A different milestone on the same goal → allow. A NULL
milestone matches only NULL, exactly like ``IS NOT DISTINCT FROM`` in the
create-time dedup, ``list_planning_targets``, and the
``link_request_memory`` guard.
"""

import json
from uuid import UUID

import pytest_asyncio
from mcp.server import MCPServer as FastMCP

from lucent.auth import set_current_user
from lucent.db.requests import RequestRepository
from lucent.tools.requests import register_request_tools

# ── Fixtures ─────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def repo(db_pool):
    return RequestRepository(db_pool)


@pytest_asyncio.fixture
async def mcp(db_pool):
    m = FastMCP("test")
    register_request_tools(m)
    return m


@pytest_asyncio.fixture
async def auth_user(test_user):
    set_current_user(
        {
            "id": test_user["id"],
            "organization_id": test_user["organization_id"],
            "role": "member",
            "display_name": "Test User",
            "email": "test@test.com",
        }
    )
    yield test_user
    set_current_user(None)


@pytest_asyncio.fixture(autouse=True)
async def cleanup_request_rows(db_pool, test_organization):
    """Delete requests (FK to users) before the org/user fixtures tear down."""
    yield
    org_id = test_organization["id"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM requests WHERE organization_id = $1", org_id
        )
        await conn.execute(
            "DELETE FROM agent_definitions WHERE organization_id = $1", org_id
        )


# ── Helpers ──────────────────────────────────────────────────────────────


async def _call(mcp, tool_name: str, args: dict) -> dict:
    return json.loads(await mcp._tool_manager.call_tool(tool_name, args, None))


async def _make_goal(
    db_pool,
    org_id,
    *,
    milestones,
    status="active",
    username="test-user",
):
    meta = {"status": status, "milestones": milestones}
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO memories
                   (content, type, organization_id, username, metadata)
               VALUES ('goal-dedup-test', 'goal', $1::uuid, $2, $3::jsonb)
               RETURNING id""",
            org_id,
            username,
            meta,
        )
    return str(row["id"])


async def _grant_memory_read(db_pool, memory_id, user_id) -> None:
    """Give the test user a read clearance so the memory tools can see it."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO auth_clearances
                   (auth_id, role, principal_type, principal_id, granted_by)
               SELECT auth_id, 'read', 'user', $2, $2
               FROM memories WHERE id = $1::uuid
               ON CONFLICT DO NOTHING""",
            memory_id,
            user_id,
        )


async def _ensure_code_agent(db_pool, user) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO agent_definitions "
            "(name, organization_id, content, status, owner_user_id) "
            "VALUES ($1, $2, $3, 'active', $4) "
            "ON CONFLICT (name, organization_id) DO UPDATE SET "
            "status = 'active', owner_user_id = EXCLUDED.owner_user_id",
            "code",
            user["organization_id"],
            "test definition",
            user["id"],
        )


async def _count_requests_for_goal(db_pool, org_id, goal_id) -> int:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM requests "
            "WHERE organization_id = $1::uuid AND goal_memory_id = $2::uuid",
            org_id,
            goal_id,
        )


async def _count_task_rows(db_pool, org_id) -> int:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM tasks WHERE organization_id = $1::uuid",
            org_id,
        )


async def _count_requests(db_pool, org_id) -> int:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM requests WHERE organization_id = $1::uuid",
            org_id,
        )


async def _make_context_memory(db_pool, org_id, *, username="test-user"):
    """A plain (non-goal) memory, the normal target of a context link."""
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO memories
                   (content, type, organization_id, username, metadata)
               VALUES ('context memory', 'technical', $1::uuid, $2, '{}'::jsonb)
               RETURNING id""",
            org_id,
            username,
        )
    return str(row["id"])


async def _request_row(db_pool, request_id) -> dict:
    async with db_pool.acquire() as conn:
        return dict(
            await conn.fetchrow(
                "SELECT * FROM requests WHERE id = $1::uuid", request_id
            )
        )


async def _task_statuses(db_pool, request_id) -> list[str]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT status FROM tasks WHERE request_id = $1::uuid "
            "ORDER BY sequence_order, created_at",
            request_id,
        )
    return [row["status"] for row in rows]


_SPEC = [{"title": "Do the work", "agent_type": "code"}]


# ── Direction 1: a different milestone on the same goal is ALLOWED ──────


async def test_different_milestone_on_same_goal_succeeds(
    repo, test_organization, db_pool, test_user
):
    """PRIMARY REQUIREMENT. An open (G, m1) request must not block (G, m2).

    This is the bug Kyle hit: an auth request on milestone 1 blocked a
    packaging request on milestone 6.
    """
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[
            {"description": "Auth", "status": "active"},
            {"description": "Packaging", "status": "active"},
        ],
    )

    m1 = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Auth request",
        source="cognitive",
        created_by=str(test_user["id"]),
        goal_id=gid,
        goal_milestone_index=1,
        task_specs=_SPEC,
    )
    assert m1.get("status") != "skipped", m1
    assert len(m1["task_ids"]) == 1

    m2 = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Packaging request",
        source="cognitive",
        created_by=str(test_user["id"]),
        goal_id=gid,
        goal_milestone_index=2,
        task_specs=_SPEC,
    )
    # The regression: this second request is genuine new work.
    assert m2.get("status") != "skipped", m2
    assert str(m2["id"]) != str(m1["id"])
    assert UUID(str(m2["id"]))
    assert len(m2["task_ids"]) == 1

    assert await _count_requests_for_goal(db_pool, org_id, gid) == 2


# ── Direction 2: an EXACT duplicate is refused, non-destructively ──────


async def test_exact_duplicate_is_refused_without_creating_or_cancelling(
    repo, test_organization, db_pool, test_user
):
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[{"description": "Only", "status": "active"}],
    )

    first = await repo.create_request_with_tasks(
        org_id=org_id,
        title="First attempt",
        source="cognitive",
        created_by=str(test_user["id"]),
        goal_id=gid,
        goal_milestone_index=1,
        task_specs=_SPEC,
    )
    assert first.get("status") != "skipped", first
    requests_before = await _count_requests_for_goal(db_pool, org_id, gid)
    tasks_before = await _count_task_rows(db_pool, org_id)

    dup = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Duplicate attempt, different wording",
        source="cognitive",
        created_by=str(test_user["id"]),
        goal_id=gid,
        goal_milestone_index=1,
        task_specs=_SPEC,
    )

    # Documented refusal contract.
    assert dup.get("status") == "skipped", dup
    assert dup.get("reason") == "duplicate_goal_milestone", dup
    assert dup.get("existing_request_id") == str(first["id"]), dup

    # No new request row and no new task rows.
    assert await _count_requests_for_goal(db_pool, org_id, gid) == requests_before
    assert await _count_task_rows(db_pool, org_id) == tasks_before

    # The refusal is non-destructive: the existing request was not cancelled
    # and its tasks were not cancelled.
    existing = await _request_row(db_pool, first["id"])
    assert existing["status"] not in ("cancelled", "completed")
    assert existing["completed_at"] is None
    assert await _task_statuses(db_pool, first["id"]) == ["pending"]


# ── Regression: the NULL-milestone widening must not over-block ────────


async def test_open_null_milestone_request_does_not_block_per_milestone(
    repo, test_organization, db_pool, test_user
):
    """A whole-goal (NULL milestone) request matches only NULL.

    The create-time dedup used to read
    ``goal_milestone_index IS NOT DISTINCT FROM $3 OR goal_milestone_index
    IS NULL``, so an open NULL-milestone request blocked every per-milestone
    request on the goal. Build the NULL row through the real late-link path
    (which is also what the mirror write produces), then assert milestone 1
    can still be created.
    """
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[
            {"description": "One", "status": "active"},
            {"description": "Two", "status": "active"},
        ],
    )

    whole = await repo.create_request(
        title="Whole-goal work",
        org_id=org_id,
        source="cognitive",
        created_by=str(test_user["id"]),
    )
    link = await repo.link_request_memory(
        str(whole["id"]), gid, "goal", org_id=org_id
    )
    assert isinstance(link, dict)
    assert "duplicate_of" not in link

    # The mirror write gives the request a NULL milestone index.
    whole_row = await _request_row(db_pool, whole["id"])
    assert str(whole_row["goal_memory_id"]) == gid
    assert whole_row["goal_milestone_index"] is None

    m1 = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Milestone 1 work",
        source="cognitive",
        created_by=str(test_user["id"]),
        goal_id=gid,
        goal_milestone_index=1,
        task_specs=_SPEC,
    )
    # The widening regression: this must NOT be deduced as a duplicate.
    assert m1.get("status") != "skipped", m1
    assert str(m1["id"]) != str(whole["id"])
    assert len(m1["task_ids"]) == 1

    # And the whole-goal request is still open/untouched.
    assert (await _request_row(db_pool, whole["id"]))["status"] not in (
        "cancelled",
        "completed",
    )


# ── Planner: the strict key, both directions ──────────────────────────


async def test_planner_offers_milestone_work_despite_open_whole_goal_request(
    repo, test_organization, db_pool
):
    """Regression: an open NULL-milestone request must not hide milestones.

    ``list_planning_targets`` used to read
    ``goal_milestone_index IS NOT DISTINCT FROM $3 OR goal_milestone_index
    IS NULL``, so a single open whole-goal request hid every per-milestone
    target of that goal. NULL now matches only NULL.
    """
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[
            {"description": "Auth", "status": "active"},
            {"description": "Packaging", "status": "active"},
        ],
    )

    whole = await repo.create_request(
        title="Whole-goal work", org_id=org_id, source="cognitive"
    )
    link = await repo.link_request_memory(
        str(whole["id"]), gid, "goal", org_id=org_id
    )
    assert isinstance(link, dict) and "duplicate_of" not in link
    whole_row = await _request_row(db_pool, whole["id"])
    assert str(whole_row["goal_memory_id"]) == gid
    assert whole_row["goal_milestone_index"] is None

    offered = {
        t["goal_id"]: t
        for t in await repo.list_planning_targets(org_id, role="daemon")
    }
    assert gid in offered, offered
    assert offered[gid]["next_milestone_index"] == 1


async def test_planner_refuses_milestone_with_exact_open_request(
    repo, test_organization, db_pool, test_user
):
    """The refusal direction: an open (G, m1) means the planner must not
    offer (G, m1) again."""
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[
            {"description": "Auth", "status": "active"},
            {"description": "Packaging", "status": "active"},
        ],
    )

    first = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Auth request",
        source="cognitive",
        created_by=str(test_user["id"]),
        goal_id=gid,
        goal_milestone_index=1,
        task_specs=_SPEC,
    )
    assert first.get("status") != "skipped", first

    targets = await repo.list_planning_targets(org_id, role="daemon")
    assert gid not in [t["goal_id"] for t in targets]


# ── Planner visibility: the structured field must be populated ─────────


async def test_create_with_memory_ids_goal_link_is_planner_visible(
    repo, test_organization, db_pool
):
    """A goal linked via memory_ids at create time must set goal_memory_id.

    ``list_planning_targets`` dedups on the structured columns only. A link
    that lives solely in ``request_memories`` is invisible to the planner, so
    it would start duplicate work for the same goal every cycle (a7c12b65).

    The goal here has no milestones: a whole-goal link is the (G, NULL) key,
    which is exactly what blocks an open-ended goal's candidate. A
    milestoned goal is not hidden by a NULL-milestone request (strict key).
    """
    org_id = str(test_organization["id"])
    gid = await _make_goal(db_pool, org_id, milestones=[])

    req = await repo.create_request(
        title="Goal work created via memory_ids",
        org_id=org_id,
        source="cognitive",
        memory_ids=[{"id": gid, "relation": "goal"}],
    )

    row = await _request_row(db_pool, req["id"])
    assert str(row["goal_memory_id"]) == gid
    assert row["goal_milestone_index"] is None

    targets = await repo.list_planning_targets(org_id, role="daemon")
    assert gid not in [t["goal_id"] for t in targets]


# ── Legacy memory_ids dedup: relation and strict key ───────────────────


async def test_memory_ids_context_link_to_already_linked_memory_succeeds(
    repo, test_organization, db_pool, test_user
):
    """The over-blocking regression: a context link is never a duplicate.

    The legacy ``memory_ids`` dedup blocked on ANY row in
    ``request_memories`` for a passed memory id, ignoring ``rm.relation``.
    Attaching a context memory that another open request happened to
    reference was therefore refused with a pre-existing request id.
    """
    org_id = str(test_organization["id"])
    ctx = await _make_context_memory(db_pool, org_id)

    first = await repo.create_request(
        title="First request",
        org_id=org_id,
        source="cognitive",
        created_by=str(test_user["id"]),
        memory_ids=[{"id": ctx, "relation": "context"}],
    )
    assert first.get("status") != "skipped", first

    second = await repo.create_request(
        title="Second request sharing the context memory",
        org_id=org_id,
        source="cognitive",
        created_by=str(test_user["id"]),
        memory_ids=[{"id": ctx, "relation": "context"}],
    )
    assert second.get("status") != "skipped", second
    assert str(second["id"]) != str(first["id"])
    assert UUID(str(second["id"]))
    assert await _count_requests(db_pool, org_id) == 2


async def test_memory_ids_goal_linked_as_context_is_not_a_duplicate(
    repo, test_organization, db_pool, test_user
):
    """A goal memory attached as context must not collide with an open
    request that legitimately advances that goal."""
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[{"description": "Only", "status": "active"}],
    )

    whole = await repo.create_request(
        title="Whole-goal work", org_id=org_id, source="cognitive"
    )
    link = await repo.link_request_memory(
        str(whole["id"]), gid, "goal", org_id=org_id
    )
    assert isinstance(link, dict) and "duplicate_of" not in link

    ctx_req = await repo.create_request(
        title="Uses the goal's text as context",
        org_id=org_id,
        source="cognitive",
        created_by=str(test_user["id"]),
        memory_ids=[{"id": gid, "relation": "context"}],
    )
    assert ctx_req.get("status") != "skipped", ctx_req
    assert str(ctx_req["id"]) != str(whole["id"])

    row = await _request_row(db_pool, ctx_req["id"])
    assert row["goal_memory_id"] is None
    assert row["goal_milestone_index"] is None


async def test_memory_ids_exact_whole_goal_duplicate_is_refused(
    repo, test_organization, db_pool, test_user
):
    """The refusal direction through the legacy path: same (goal, NULL)
    key → skipped contract, no request row, no task rows."""
    org_id = str(test_organization["id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[{"description": "Only", "status": "active"}],
    )

    first = await repo.create_request(
        title="Goal work via memory_ids",
        org_id=org_id,
        source="cognitive",
        created_by=str(test_user["id"]),
        memory_ids=[{"id": gid, "relation": "goal"}],
    )
    assert first.get("status") != "skipped", first
    first_row = await _request_row(db_pool, first["id"])
    assert str(first_row["goal_memory_id"]) == gid
    assert first_row["goal_milestone_index"] is None

    requests_before = await _count_requests(db_pool, org_id)
    tasks_before = await _count_task_rows(db_pool, org_id)

    dup = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Duplicate goal work, different wording",
        source="cognitive",
        created_by=str(test_user["id"]),
        memory_ids=[{"id": gid, "relation": "goal"}],
        task_specs=_SPEC,
    )
    assert dup.get("status") == "skipped", dup
    assert dup.get("reason") == "duplicate_goal_milestone", dup
    assert dup.get("detail"), dup
    assert dup.get("existing_request_id") == str(first["id"]), dup

    # No row and no task rows — and the raw repository path does not mark
    # the outcome as a pre-existing success.
    assert await _count_requests(db_pool, org_id) == requests_before
    assert await _count_task_rows(db_pool, org_id) == tasks_before

    raw = await repo.create_request(
        title="Another duplicate attempt",
        org_id=org_id,
        source="cognitive",
        created_by=str(test_user["id"]),
        memory_ids=[{"id": gid, "relation": "goal"}],
    )
    assert raw.get("status") == "skipped", raw
    assert "_preexisting" not in raw, raw
    assert await _count_requests(db_pool, org_id) == requests_before


# ── Tool layer: refusal shape and no create-then-cancel ────────────────


async def test_create_tool_refusal_returns_skip_contract(
    mcp, auth_user, repo, db_pool
):
    org_id = str(auth_user["organization_id"])
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[{"description": "Only", "status": "active"}],
        username=f"test_user_{auth_user['id']}",
    )
    await _ensure_code_agent(db_pool, auth_user)

    first = await _call(
        mcp,
        "create_request",
        {
            "title": "First plan",
            "goal_id": gid,
            "goal_milestone_index": 1,
            "task_plan": [{"title": "Step one", "agent_type": "code"}],
        },
    )
    assert first.get("status") != "skipped", first
    assert len(first["task_ids"]) == 1

    dup = await _call(
        mcp,
        "create_request",
        {
            "title": "Second plan for the same milestone",
            "goal_id": gid,
            "goal_milestone_index": 1,
            "task_plan": [{"title": "Step one again", "agent_type": "code"}],
        },
    )

    assert dup.get("status") == "skipped", dup
    assert dup.get("reason") == "duplicate_goal_milestone", dup
    assert dup.get("note"), dup
    assert dup.get("existing_request_id") == first["id"], dup
    assert "cancelled" not in dup, dup

    # Nothing was written and nothing was cancelled.
    assert await _count_requests_for_goal(db_pool, org_id, gid) == 1
    row = await _request_row(db_pool, first["id"])
    assert row["status"] not in ("cancelled", "completed")
    assert row["completed_at"] is None
    assert await _task_statuses(db_pool, first["id"]) == ["pending"]


async def test_link_tool_duplicate_refusal_does_not_cancel_request(
    mcp, auth_user, repo, db_pool
):
    """The late-link refusal must not auto-cancel the caller's request.

    Creating-then-cancelling was the destructive defect: the tool called
    ``update_request_status(..., 'cancelled')``, which also cancelled the
    request's tasks. The refusal is now purely advisory.
    """
    org_id = str(auth_user["organization_id"])
    uname = f"test_user_{auth_user['id']}"
    gid = await _make_goal(
        db_pool,
        org_id,
        milestones=[{"description": "Only", "status": "active"}],
        username=uname,
    )
    await _grant_memory_read(db_pool, gid, auth_user["id"])

    # An open whole-goal (NULL milestone) request exists.
    existing = await repo.create_request(
        title="Existing whole-goal work",
        org_id=org_id,
        source="cognitive",
    )
    link = await repo.link_request_memory(
        str(existing["id"]), gid, "goal", org_id=org_id
    )
    assert isinstance(link, dict) and "duplicate_of" not in link

    # A second request was created without goal_id (REST/daemon style) and
    # is now being linked to the same goal (same NULL milestone key).
    victim = await repo.create_request_with_tasks(
        org_id=org_id,
        title="Late-linked duplicate",
        source="cognitive",
        task_specs=_SPEC,
    )
    victim_id = str(victim["id"])

    result = await _call(
        mcp,
        "link_request_memory",
        {"request_id": victim_id, "memory_id": gid, "relation": "goal"},
    )

    assert result.get("status") == "skipped", result
    assert result.get("reason"), result
    assert result.get("note"), result
    assert result.get("existing_request_id") == str(existing["id"]), result
    assert "cancelled" not in result, result

    # Non-destructive: the request and its tasks are untouched.
    row = await _request_row(db_pool, victim_id)
    assert row["status"] not in ("cancelled", "completed")
    assert row["completed_at"] is None
    assert await _task_statuses(db_pool, victim_id) == ["pending"]
    assert (await _request_row(db_pool, existing["id"]))["status"] not in (
        "cancelled",
        "completed",
    )
