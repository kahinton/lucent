"""Integration tests for request/activity web routes in web/routes.py.

Tests the HTML-serving endpoints:
- GET  /activity                          (list with filtering)
- GET  /requests                          (redirect to /activity)
- GET  /activity/{id}                     (request detail page)
- GET  /requests/{id}                     (request detail alias)
- POST /requests/tasks/{task_id}/retry    (retry a failed task)

Uses real DB sessions + CSRF tokens through the full ASGI stack.
"""

import json
from uuid import UUID, uuid4

import httpx
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    SESSION_COOKIE_NAME,
    create_session,
)
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.api_key import ApiKeyRepository
from lucent.db.requests import RequestRepository

# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def web_prefix(db_pool):
    """Unique prefix and cleanup for web request tests."""
    test_id = str(uuid4())[:8]
    prefix = f"test_webreq_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
        # Clean task events and memory links first (FK deps)
        await conn.execute(
            "DELETE FROM task_events WHERE task_id IN "
            "(SELECT id FROM tasks WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM task_memories WHERE task_id IN "
            "(SELECT id FROM tasks WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM tasks WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        # schedule_runs references requests, so it must go before them.
        await conn.execute(
            "DELETE FROM schedule_runs WHERE schedule_id IN "
            "(SELECT id FROM schedules WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM schedules WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM requests WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM memory_audit_log WHERE memory_id IN "
            "(SELECT id FROM memories WHERE username LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM memory_access_log WHERE memory_id IN "
            "(SELECT id FROM memories WHERE username LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute("DELETE FROM memories WHERE username LIKE $1", f"{prefix}%")
        await conn.execute(
            "DELETE FROM api_keys WHERE user_id IN "
            "(SELECT id FROM users WHERE external_id LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute("DELETE FROM users WHERE external_id LIKE $1", f"{prefix}%")
        await conn.execute("DELETE FROM organizations WHERE name LIKE $1", f"{prefix}%")


@pytest_asyncio.fixture
async def web_user(db_pool, web_prefix):
    """Create user + org for web tests and return (user, org, session_token)."""
    org_repo = OrganizationRepository(db_pool)
    org = await org_repo.create(name=f"{web_prefix}org")
    user_repo = UserRepository(db_pool)
    user = await user_repo.create(
        external_id=f"{web_prefix}user",
        provider="local",
        organization_id=org["id"],
        email=f"{web_prefix}user@test.com",
        display_name=f"{web_prefix}User",
    )
    token = await create_session(db_pool, user["id"])
    return user, org, token


@pytest_asyncio.fixture
async def client(db_pool, web_user):
    """httpx client with session + CSRF cookies pre-set."""
    _user, _org, session_token = web_user
    csrf_token = "test-csrf-token-req123"

    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={
            SESSION_COOKIE_NAME: session_token,
            CSRF_COOKIE_NAME: csrf_token,
        },
    ) as c:
        c._csrf_token = csrf_token  # type: ignore[attr-defined]
        yield c


@pytest_asyncio.fixture
async def sample_request(db_pool, web_user):
    """Create a sample request and return it."""
    user, org, _token = web_user
    repo = RequestRepository(db_pool)
    return await repo.create_request(
        title="Web Test Request",
        org_id=str(org["id"]),
        description="A request created for web route testing",
        source="user",
        priority="medium",
        created_by=str(user["id"]),
    )


@pytest_asyncio.fixture
async def request_with_task(db_pool, web_user, sample_request):
    """Create a request with one task attached and return (request, task)."""
    _user, org, _token = web_user
    repo = RequestRepository(db_pool)
    task = await repo.create_task(
        request_id=str(sample_request["id"]),
        title="Web Test Task",
        org_id=str(org["id"]),
        description="A task for testing",
        agent_type="code",
    )
    return sample_request, task


@pytest_asyncio.fixture
async def failed_task(db_pool, request_with_task, web_user):
    """Create a request with a failed task."""
    req, task = request_with_task
    _user, org, _token = web_user
    repo = RequestRepository(db_pool)
    await repo.claim_task(str(task["id"]), "inst-test", org_id=str(org["id"]))
    await repo.fail_task(str(task["id"]), "Simulated failure for testing", org_id=str(org["id"]))
    return req, task


def _csrf_data(client: httpx.AsyncClient, extra: dict | None = None) -> dict:
    """Build form data dict with CSRF token included."""
    data = {CSRF_FIELD_NAME: client._csrf_token}  # type: ignore[attr-defined]
    if extra:
        data.update(extra)
    return data


async def _promote_web_user(db_pool, user: dict, role: str = "admin") -> None:
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET role = $2 WHERE id = $1", user["id"], role)


# ============================================================================
# GET /ui/live-status
# ============================================================================


class TestLiveStatus:
    async def test_returns_authenticated_navigation_badge_counts(self, client):
        response = await client.get("/ui/live-status")

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        badges = response.json()["badges"]
        assert set(badges) == {
            "activity", "consents", "definitions", "files", "handoffs", "sandboxes"
        }
        assert all(isinstance(count, int) and count >= 0 for count in badges.values())


# ============================================================================
# GET /activity — list
# ============================================================================


class TestActivityList:
    async def test_list_returns_html(self, client, sample_request):
        resp = await client.get("/activity")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        # Single control row: a plain GET form that still works without JS.
        assert '<form method="GET" action="/activity"' in resp.text
        assert 'name="source"' in resp.text
        assert 'name="status"' in resp.text
        assert 'name="q"' in resp.text
        assert 'value="user,cognitive,daemon"' in resp.text

    async def test_list_has_no_ai_sparkle_badge(self, client, sample_request):
        """The page header must not lead with a generic AI sparkle glyph.

        Scoped to the page's own header block: base.html legitimately uses
        sparkle icons elsewhere (delegated-work panels), and this change is
        about the Activity page not advertising itself with one.
        """
        resp = await client.get("/activity")
        header = resp.text.split("<h1", 1)[0].rsplit("activity-live-content", 1)[-1]
        assert "bg-gradient-to-br from-primary-400" not in header
        assert "<h1" in resp.text

    async def test_completed_card_uses_the_theme_teal_border(
        self, client, db_pool, web_user
    ):
        """A finished-but-unseen request is marked with teal, not emerald."""
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Teal border probe",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        await repo.update_request_status(str(req["id"]), "completed", str(org["id"]))

        resp = await client.get("/activity")

        # Completed and never viewed → unviewed_completion true.
        assert "border-primary-500" in resp.text
        assert "border-emerald-400" not in resp.text

    async def test_live_refresh_returns_full_marked_region(self, client, sample_request):
        pagination = await client.get("/activity", headers={"HX-Request": "true"})
        live_refresh = await client.get(
            "/activity",
            headers={"HX-Request": "true", "X-Live-Refresh": "true"},
        )

        assert 'id="activity-live-content"' not in pagination.text
        assert 'id="activity-live-content"' in live_refresh.text

    async def test_list_contains_request_title(self, client, sample_request):
        resp = await client.get("/activity")
        assert "Web Test Request" in resp.text

    async def test_queued_tasks_page_lists_visible_backlog(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Queued Web Request",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        await repo.create_task(
            request_id=str(req["id"]),
            title="Queued Web Task",
            org_id=str(org["id"]),
        )

        activity = await client.get("/activity")
        assert activity.status_code == 200
        assert 'href="/activity/queue"' in activity.text

        queued = await client.get("/activity/queue")
        assert queued.status_code == 200
        assert "Queued Web Task" in queued.text
        assert "Queued Web Request" in queued.text

    async def test_activity_excludes_peer_queued_tasks(self, client, db_pool, web_user):
        user, org, _token = web_user
        peer = await UserRepository(db_pool).create(
            external_id=f"peer_{uuid4()}",
            provider="local",
            organization_id=org["id"],
            email=f"peer_{uuid4()}@test.com",
            display_name="Peer",
        )
        repo = RequestRepository(db_pool)
        peer_request = await repo.create_request(
            title="Peer Queued Request",
            org_id=str(org["id"]),
            created_by=str(peer["id"]),
        )
        await repo.create_task(
            request_id=str(peer_request["id"]),
            title="Peer Queued Task",
            org_id=str(org["id"]),
        )

        summary = await repo.get_active_summary(
            str(org["id"]), requester_user_id=str(user["id"])
        )
        response = await client.get("/activity")

        assert summary["tasks"]["queued"] == 0
        assert response.status_code == 200
        assert "Peer Queued Request" not in response.text

    async def test_list_filter_by_status(self, client, sample_request):
        resp = await client.get("/activity", params={"status": "pending"})
        assert resp.status_code == 200

    async def test_active_filter_matches_active_summary(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        active_statuses = ("in_progress", "review", "needs_rework")
        for status in active_statuses:
            request = await repo.create_request(
                title=f"Active {status}",
                org_id=str(org["id"]),
                created_by=str(user["id"]),
            )
            await repo.update_request_status(str(request["id"]), status, str(org["id"]))
        completed = await repo.create_request(
            title="Completed control request",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        await repo.update_request_status(str(completed["id"]), "completed", str(org["id"]))

        resp = await client.get("/activity", params={"status": "active"})

        assert resp.status_code == 200
        # Summary card's "active" link (requests_list.html): literal template
        # text — Jinja autoescape only escapes variable output, so query
        # separators render as raw "&".
        assert (
            'href="/activity?status=active&per_page=25'
            '&source=user,cognitive,daemon,schedule"' in resp.text
        )
        for status in active_statuses:
            assert f"Active {status}" in resp.text
        assert "Completed control request" not in resp.text

    async def test_list_filter_by_source(self, client, sample_request):
        resp = await client.get("/activity", params={"source": "user"})
        assert resp.status_code == 200
        assert "Web Test Request" in resp.text

    async def test_list_filter_nonmatching_source(self, client, sample_request):
        resp = await client.get("/activity", params={"source": "daemon"})
        assert resp.status_code == 200
        # Request was created with source="user", should not appear
        assert "Web Test Request" not in resp.text

    async def test_list_searches_title(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        match = await repo.create_request(
            title="Find the misplaced river gauge",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        other = await repo.create_request(
            title="Unrelated payroll question",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )

        resp = await client.get("/activity", params={"q": "river gauge"})

        assert resp.status_code == 200
        assert match["title"] in resp.text
        assert other["title"] not in resp.text

    async def test_list_searches_description(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        match = await repo.create_request(
            title="Quarterly review",
            description="Needs a summary of the watershed sampling results.",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )

        resp = await client.get("/activity", params={"q": "watershed"})

        assert resp.status_code == 200
        assert match["title"] in resp.text

    async def test_search_wildcards_are_escaped(self, client, db_pool, web_user):
        """A literal '%' must not turn the search into "match everything".

        Without escaping, '%%%' would be a LIKE pattern matching every row —
        a silently wrong result rather than an obvious failure.
        """
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        await repo.create_request(
            title="Escape probe request",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )

        resp = await client.get("/activity", params={"q": "%"})

        assert resp.status_code == 200
        assert "Escape probe request" not in resp.text
        assert "No requests match" in resp.text

    async def test_search_with_no_matches_explains_itself(self, client, sample_request):
        resp = await client.get("/activity", params={"q": "zzz-no-such-request"})
        assert resp.status_code == 200
        assert "No requests match" in resp.text

    async def test_search_persists_in_the_input_and_pagination(
        self, client, db_pool, web_user
    ):
        """The query must survive a re-render and page navigation."""
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        for index in range(3):
            await repo.create_request(
                title=f"Persisted search target {index}",
                org_id=str(org["id"]),
                created_by=str(user["id"]),
            )

        resp = await client.get(
            "/activity", params={"q": "Persisted search", "per_page": 10}
        )

        assert resp.status_code == 200
        # Echoed back into the search box...
        assert 'value="Persisted search"' in resp.text
        # ...and carried into pagination links (urlencoded, so "+" or "%20").
        assert "q=Persisted+search" in resp.text or "q=Persisted%20search" in resp.text

    async def test_workflow_scope_filter(self, client, db_pool, web_user):
        """The scope dropdown's "Workflows" option maps to source=schedule."""
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        workflow_req = await repo.create_request(
            title="Workflow source probe",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
            source="schedule",
        )
        normal_req = await repo.create_request(
            title="Normal source probe",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
            source="user",
        )

        resp = await client.get("/activity", params={"source": "schedule"})

        assert resp.status_code == 200
        assert workflow_req["title"] in resp.text
        assert normal_req["title"] not in resp.text

    async def test_list_groups_approvals_running_and_finished_outputs(
        self, client, db_pool, web_user
    ):
        user, org, _token = web_user
        await _promote_web_user(db_pool, user)
        repo = RequestRepository(db_pool)

        approval = await repo.create_request(
            title="Lane Approval Request",
            org_id=str(org["id"]),
            description="Needs human approval before running",
            source="cognitive",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )
        running = await repo.create_request(
            title="Lane Running Request",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
        )
        running_task = await repo.create_task(
            request_id=str(running["id"]),
            title="Currently running task",
            org_id=str(org["id"]),
            agent_type="code",
        )
        await repo.claim_task(str(running_task["id"]), "web-running", org_id=str(org["id"]))

        completed = await repo.create_request(
            title="Lane Completed Request",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
        )
        completed_task = await repo.create_task(
            request_id=str(completed["id"]),
            title="Completed output task",
            org_id=str(org["id"]),
            agent_type="documentation",
        )
        await repo.create_task_output(
            task_id=str(completed_task["id"]),
            org_id=str(org["id"]),
            output={"title": "Completion artifact", "external_id": "artifact-1"},
            created_by=str(user["id"]),
        )
        await repo.update_request_status(str(completed["id"]), "completed", str(org["id"]))

        resp = await client.get("/activity")

        assert resp.status_code == 200
        assert "Needs approval" in resp.text
        assert "Lane Approval Request" in resp.text
        assert f'hx-post="/daemon/review/{approval["id"]}/action"' in resp.text
        assert "Running now" in resp.text
        assert "Lane Running Request" in resp.text
        assert "Finished and recent" in resp.text
        assert "Lane Completed Request" in resp.text
        assert "Finished since last viewed" in resp.text
        assert "1 output" in resp.text

    async def test_detail_marks_completed_request_viewed(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="View Clears Finished Highlight",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
        )
        await repo.update_request_status(str(req["id"]), "completed", str(org["id"]))

        before = await client.get("/activity", params={"status": "completed"})
        assert before.status_code == 200
        assert "View Clears Finished Highlight" in before.text
        assert "Finished since last viewed" in before.text

        detail = await client.get(f"/activity/{req['id']}")
        assert detail.status_code == 200

        after = await client.get("/activity", params={"status": "completed"})
        assert after.status_code == 200
        assert "View Clears Finished Highlight" in after.text
        assert "Finished since last viewed" not in after.text

    async def test_list_unauthenticated_redirects(self, db_pool):
        """No session cookie → redirect to login."""
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/activity", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")


# ============================================================================
# GET /requests — redirect
# ============================================================================


class TestRequestsRedirect:
    async def test_redirect_to_activity(self, client):
        resp = await client.get("/requests", follow_redirects=False)
        assert resp.status_code == 301
        assert resp.headers.get("location") == "/activity"

    async def test_redirect_preserves_query_string(self, client):
        resp = await client.get("/requests", params={"status": "pending"}, follow_redirects=False)
        assert resp.status_code == 301
        location = resp.headers.get("location", "")
        assert location.startswith("/activity?")
        assert "status=pending" in location


# ============================================================================
# GET /activity/{request_id} — detail
# ============================================================================


class TestRequestDetail:
    async def test_detail_returns_html(self, client, sample_request):
        resp = await client.get(f"/activity/{sample_request['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_title(self, client, sample_request):
        resp = await client.get(f"/activity/{sample_request['id']}")
        assert "Web Test Request" in resp.text

    async def test_detail_via_requests_path(self, client, sample_request):
        """The /requests/{id} alias also works."""
        resp = await client.get(f"/requests/{sample_request['id']}")
        assert resp.status_code == 200
        assert "Web Test Request" in resp.text

    async def test_detail_shows_task(self, client, request_with_task):
        req, task = request_with_task
        resp = await client.get(f"/activity/{req['id']}")
        assert resp.status_code == 200
        assert "Web Test Task" in resp.text

    async def test_detail_shows_script_tool_access_without_key_material(
        self, client, db_pool, request_with_task, web_user
    ):
        """Declared tools and write policy are visible before a script runs.

        A minted key is reported only as "Yes"; neither the plaintext key nor
        its stored lookup prefix may appear on the page.
        """
        user, org, _token = web_user
        req, task = request_with_task
        async with db_pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks
                      SET task_kind = 'script',
                          execution_config = $2::jsonb
                    WHERE id = $1""",
                task["id"],
                '{"source": "inline", "script": "print(1)",'
                ' "tool_access": {"tools": ["search_memories"],'
                ' "allow_writes": true}}',
            )

        resp = await client.get(f"/activity/{req['id']}")
        assert resp.status_code == 200
        assert "Tool access" in resp.text
        assert "search_memories" in resp.text
        assert "Allowed" in resp.text
        assert "No retained key record" in resp.text

        _record, plain_key = await ApiKeyRepository(db_pool).create(
            user_id=UUID(str(user["id"])),
            organization_id=UUID(str(org["id"])),
            name=f"script-tool-{task['id']}-feed1234",
            scopes=["script-tool-access"],
        )

        resp = await client.get(f"/activity/{req['id']}")
        assert "No retained key record" not in resp.text
        assert plain_key not in resp.text
        assert _record["key_prefix"] not in resp.text

    async def test_detail_names_the_workflow_that_created_the_request(
        self, client, db_pool, web_user
    ):
        """"Lucent" is not an answer to "which job made this?".

        The page must name the workflow a background request came from, and
        link to it, or a person has no way to trace the work back.
        """
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="[Scheduled] Morning Briefing",
            org_id=str(org["id"]),
            source="schedule",
            created_by=str(user["id"]),
        )
        async with db_pool.acquire() as conn:
            schedule = await conn.fetchrow(
                """INSERT INTO schedules (
                       organization_id, created_by, title, description,
                       schedule_type, cron_expression, prompt, status, enabled,
                       trigger_type
                   ) VALUES ($1::uuid, $2::uuid, 'Morning Briefing', '', 'cron',
                             '0 7 * * *', 'brief me', 'active', TRUE, 'schedule')
                   RETURNING id""",
                org["id"],
                user["id"],
            )
            await conn.execute(
                """INSERT INTO schedule_runs (schedule_id, request_id, status, started_at)
                   VALUES ($1::uuid, $2::uuid, 'completed', NOW())""",
                schedule["id"],
                req["id"],
            )

        resp = await client.get(f"/activity/{req['id']}")

        assert resp.status_code == 200
        assert 'data-request-origin="workflow"' in resp.text
        assert "Where this came from" in resp.text
        assert "Morning Briefing" in resp.text
        assert f'href="/workflows/{schedule["id"]}"' in resp.text
        # The chain ends at the request itself, so the reader can see position.
        assert "this request" in resp.text
        # The raw enum must never be the only thing shown.
        assert "Asked by" in resp.text
        assert ">Daemon<" not in resp.text

    async def test_detail_does_not_render_asked_by_as_a_raw_enum(
        self, client, db_pool, web_user
    ):
        """`daemon` is an internal value; the page must say Lucent."""
        user, org, _token = web_user
        req = await RequestRepository(db_pool).create_request(
            title="Background detail probe",
            org_id=str(org["id"]),
            source="daemon",
            created_by=str(user["id"]),
        )

        resp = await client.get(f"/activity/{req['id']}")

        assert resp.status_code == 200
        assert ">Daemon<" not in resp.text
        assert "Lucent" in resp.text

    async def test_detail_renders_the_full_work_chain_with_links(
        self, client, db_pool, web_user
    ):
        """A daemon-created request must show every hop as a link.

        The complaint that drove this: "Came from: created by the scheduled X
        workflow" tells you the name but not how to get there. The chain has to
        expose the workflow, the parent request, AND the task that created this
        one, each clickable.
        """
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        parent = await repo.create_request(
            title="[Scheduled] Learning Extraction",
            org_id=str(org["id"]),
            source="schedule",
            created_by=str(user["id"]),
        )
        parent_task = await repo.create_task(
            request_id=str(parent["id"]),
            title="Learning Extraction",
            org_id=str(org["id"]),
            agent_type="reflection",
        )
        child = await repo.create_request(
            title="Fold the amendment into the proposal",
            org_id=str(org["id"]),
            source="daemon",
            created_by=str(user["id"]),
        )
        async with db_pool.acquire() as conn:
            schedule = await conn.fetchrow(
                """INSERT INTO schedules (
                       organization_id, created_by, title, description,
                       schedule_type, cron_expression, prompt, status, enabled,
                       trigger_type
                   ) VALUES ($1::uuid, $2::uuid, 'Learning Extraction', '', 'cron',
                             '0 8 * * *', 'extract', 'active', TRUE, 'schedule')
                   RETURNING id""",
                org["id"],
                user["id"],
            )
            await conn.execute(
                """INSERT INTO schedule_runs (schedule_id, request_id, status, started_at)
                   VALUES ($1::uuid, $2::uuid, 'completed', NOW())""",
                schedule["id"],
                parent["id"],
            )
            await conn.execute(
                """INSERT INTO tool_call_audit_log (
                       organization_id, task_id, request_id, source, tool_name,
                       status, input_preview, output_preview
                   ) VALUES ($1::uuid, $2::uuid, $3::uuid,
                             'daemon.memory_maintenance_fanout', 'create_request',
                             'success', '{}'::jsonb, $4)""",
                org["id"],
                parent_task["id"],
                parent["id"],
                json.dumps({"id": str(child["id"]), "title": "probe"}),
            )

        resp = await client.get(f"/activity/{child['id']}")

        assert resp.status_code == 200
        assert "Where this came from" in resp.text
        # Hop 1: the workflow
        assert f'href="/workflows/{schedule["id"]}"' in resp.text
        # Hop 2: the parent request
        assert f'href="/activity/{parent["id"]}"' in resp.text
        # Hop 3: the specific task, anchored inside the parent request
        assert (
            f'href="/activity/{parent["id"]}#task-{parent_task["id"]}"'
            in resp.text
        )
        # And the chain terminates at this request.
        assert "this request" in resp.text
        assert "Created during memory maintenance." in resp.text

    async def test_list_names_the_job_behind_a_background_request(
        self, client, db_pool, web_user
    ):
        """A card must name its workflow, not just badge it "Lucent"."""
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="[Scheduled] Cognitive Planning",
            org_id=str(org["id"]),
            source="schedule",
            created_by=str(user["id"]),
        )
        async with db_pool.acquire() as conn:
            schedule = await conn.fetchrow(
                """INSERT INTO schedules (
                       organization_id, created_by, title, description,
                       schedule_type, cron_expression, prompt, status, enabled,
                       trigger_type
                   ) VALUES ($1::uuid, $2::uuid, 'Cognitive Planning', '', 'cron',
                             '0 * * * *', 'plan', 'active', TRUE, 'schedule')
                   RETURNING id""",
                org["id"],
                user["id"],
            )
            await conn.execute(
                """INSERT INTO schedule_runs (schedule_id, request_id, status, started_at)
                   VALUES ($1::uuid, $2::uuid, 'completed', NOW())""",
                schedule["id"],
                req["id"],
            )

        resp = await client.get("/activity", params={"source": "schedule"})

        assert resp.status_code == 200
        assert "Cognitive Planning" in resp.text
        # The badge is deliberately NOT a link: the whole card is already an
        # <a>, and nesting anchors breaks the card layout. The workflow is
        # reached from the detail page instead.
        assert f'href="/workflows/{schedule["id"]}"' not in resp.text

    async def test_list_does_not_inline_a_long_chat_title(
        self, client, db_pool, web_user
    ):
        """Chat session titles are the first user message (up to 80 chars).

        Rendering one as a card badge dumped a paragraph into the badge row and
        wrecked the card layout, so the badge must stay a compact "Chat" label
        with the full title in the tooltip.
        """
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        long_title = (
            "Hey friend! So a while ago we had you trying to do some development "
            "on your own and then we started again"
        )
        req = await repo.create_request(
            title="Chat-delegated list probe",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
        )
        async with db_pool.acquire() as conn:
            session = await conn.fetchrow(
                """INSERT INTO llm_sessions (
                       organization_id, user_id, kind, title, model
                   ) VALUES ($1::uuid, $2::uuid, 'chat', $3, 'm')
                   RETURNING id""",
                org["id"],
                user["id"],
                long_title,
            )
            await conn.execute(
                "UPDATE requests SET origin_session_id = $2::uuid WHERE id = $1::uuid",
                req["id"],
                session["id"],
            )

        resp = await client.get("/activity")

        assert resp.status_code == 200
        assert ">Chat</span>" in resp.text
        # The title belongs in the tooltip only — never as visible card text.
        assert f'title="{long_title}">Chat</span>' in resp.text
        assert f">{long_title}<" not in resp.text

    async def test_live_refresh_preserves_completed_task_output_state(
        self, client, db_pool, request_with_task, web_user
    ):
        req, task = request_with_task
        _user, org, _token = web_user
        repo = RequestRepository(db_pool)
        await repo.claim_task(str(task["id"]), "inst-test", org_id=str(org["id"]))
        await repo.complete_task(
            str(task["id"]), "# Result\n\n" + "Output " * 400, org_id=str(org["id"])
        )

        resp = await client.get(
            f"/requests/{req['id']}",
            headers={"HX-Request": "true", "X-Live-Refresh": "true"},
        )

        assert resp.status_code == 200
        assert f'id="task-{task["id"]}"' in resp.text
        # Technical detail is collapsed; the produced output is its own panel.
        assert f'id="task-{task["id"]}-technical"' in resp.text
        assert f'id="task-{task["id"]}-result"' in resp.text
        assert 'data-live-revision="' in resp.text
        assert "renderRequestMarkdown(root)" in resp.text
        assert "captureRequestLiveState(target)" in resp.text
        assert "isUnchangedRequestLiveResponse(target, event.detail.xhr.responseText)" in resp.text
        assert "htmx:afterSettle" in resp.text

    async def test_detail_not_found(self, client):
        fake_id = str(uuid4())
        resp = await client.get(f"/activity/{fake_id}")
        assert resp.status_code == 404

    async def test_detail_unauthenticated_redirects(self, db_pool, sample_request):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get(f"/activity/{sample_request['id']}", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")

    async def test_detail_shows_inline_approval_actions_for_admin(
        self, client, db_pool, web_user
    ):
        user, org, _token = web_user
        await _promote_web_user(db_pool, user)
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Approval Needed From Detail",
            org_id=str(org["id"]),
            description="Approve me from the detail page",
            source="user",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )

        resp = await client.get(f"/requests/{req['id']}")
        assert resp.status_code == 200
        assert "Lucent would like to start this work" in resp.text
        assert f'action="/requests/{req["id"]}/approval"' in resp.text
        assert 'value="approve"' in resp.text
        assert 'value="reject"' in resp.text
        assert CSRF_FIELD_NAME in resp.text

    async def test_detail_allows_owner_approval_for_non_admin(
        self, client, db_pool, web_user
    ):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Approval Needs Admin",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )

        resp = await client.get(f"/requests/{req['id']}")
        assert resp.status_code == 200
        assert f'action="/requests/{req["id"]}/approval"' in resp.text

    async def test_detail_shows_manual_review_actions_for_owner(
        self, client, db_pool, web_user
    ):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Manual Review From Detail",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
        )
        await repo.update_request_status(str(req["id"]), "review", str(org["id"]))

        resp = await client.get(f"/activity/{req['id']}")

        assert resp.status_code == 200
        assert "does it look right" in resp.text
        assert f'hx-post="/daemon/review/{req["id"]}/action"' in resp.text
        assert 'value="approve"' in resp.text
        assert 'value="reject"' in resp.text


class TestManualReviewAction:
    async def test_owner_can_approve_manual_review(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Owner Manual Review",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
        )
        await repo.update_request_status(str(req["id"]), "review", str(org["id"]))

        resp = await client.post(
            f"/daemon/review/{req['id']}/action",
            data=_csrf_data(client, {"action": "approve", "comment": "Approved by owner"}),
        )

        assert resp.status_code == 200
        updated = await repo.get_request(str(req["id"]), str(org["id"]))
        assert updated["status"] == "completed"


class TestRequestApprovalAction:
    async def test_approve_pending_request_from_detail(self, client, db_pool, web_user):
        user, org, _token = web_user
        await _promote_web_user(db_pool, user)
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Approve From Detail",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )

        resp = await client.post(
            f"/requests/{req['id']}/approval",
            data=_csrf_data(client, {"action": "approve", "comment": "Looks good"}),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        assert f"/requests/{req['id']}" in resp.headers.get("location", "")
        updated = await repo.get_request(str(req["id"]), str(org["id"]))
        assert updated["approval_status"] == "approved"
        assert updated["approval_comment"] == "Looks good"

    async def test_reject_pending_request_from_detail(self, client, db_pool, web_user):
        user, org, _token = web_user
        await _promote_web_user(db_pool, user)
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Reject From Detail",
            org_id=str(org["id"]),
            description="Needs better scoping",
            source="user",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )

        resp = await client.post(
            f"/requests/{req['id']}/approval",
            data=_csrf_data(client, {"action": "reject", "comment": "Too broad"}),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        updated = await repo.get_request(str(req["id"]), str(org["id"]))
        assert updated["approval_status"] == "rejected"
        assert updated["status"] == "rejection_processing"
        assert updated["approval_comment"] == "Too broad"

    async def test_reject_requires_comment(self, client, db_pool, web_user):
        user, org, _token = web_user
        await _promote_web_user(db_pool, user)
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Reject Requires Comment",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )

        resp = await client.post(
            f"/requests/{req['id']}/approval",
            data=_csrf_data(client, {"action": "reject", "comment": ""}),
            follow_redirects=False,
        )

        assert resp.status_code == 400

    async def test_member_can_approve_owned_request(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Member Own Approval",
            org_id=str(org["id"]),
            source="user",
            created_by=str(user["id"]),
            force_pending_approval=True,
        )

        resp = await client.post(
            f"/requests/{req['id']}/approval",
            data=_csrf_data(client, {"action": "approve"}),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        updated = await repo.get_request(str(req["id"]), str(org["id"]))
        assert updated["approval_status"] == "approved"


class TestRequestCancellation:
    async def test_cancel_owned_request(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Cancel from request detail",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )

        resp = await client.post(
            f"/requests/{req['id']}/cancel",
            data=_csrf_data(client),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        assert (await repo.get_request(str(req["id"]), str(org["id"])))["status"] == "cancelled"

    async def test_cancel_inactive_task(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Cancel task from request detail",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Inactive task",
            org_id=str(org["id"]),
        )

        resp = await client.post(
            f"/requests/tasks/{task['id']}/cancel",
            data=_csrf_data(client),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        assert (await repo.get_task(str(task["id"]), str(org["id"])))["status"] == "cancelled"

    async def test_failed_request_detail_stops_live_refresh_and_keeps_cancel_forms(
        self, client, db_pool, web_user
    ):
        """A terminal request page must not swap its action forms under a click.

        The detail page refreshes every 10s via data-live-refresh; a swap while
        the cancel form is being clicked can detach the form and lose the POST
        with no visible error.
        """
        user, org, _token = web_user
        repo = RequestRepository(db_pool)
        req = await repo.create_request(
            title="Failed cancel target",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        task = await repo.create_task(
            request_id=str(req["id"]),
            title="Still pending",
            org_id=str(org["id"]),
        )
        await repo.update_request_status(str(req["id"]), "failed", str(org["id"]))

        resp = await client.get(f"/requests/{req['id']}")

        assert resp.status_code == 200
        assert 'id="request-live-content" data-live-refresh' not in resp.text
        assert 'id="request-cancel-form"' in resp.text
        assert 'hx-preserve="true"' in resp.text
        assert f'id="task-cancel-form-{task["id"]}"' in resp.text
        assert f'action="/requests/{req["id"]}/cancel"' in resp.text

    async def test_cannot_cancel_peer_task(self, client, db_pool, web_user, web_prefix):
        user, org, _token = web_user
        peer = await UserRepository(db_pool).create(
            external_id=f"{web_prefix}peer",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}peer@test.com",
        )
        repo = RequestRepository(db_pool)
        peer_request = await repo.create_request(
            title="Peer request",
            org_id=str(org["id"]),
            created_by=str(peer["id"]),
        )
        peer_task = await repo.create_task(
            request_id=str(peer_request["id"]),
            title="Peer task",
            org_id=str(org["id"]),
        )

        resp = await client.post(
            f"/requests/tasks/{peer_task['id']}/cancel",
            data=_csrf_data(client),
            follow_redirects=False,
        )

        assert resp.status_code == 404
        assert (await repo.get_task(str(peer_task["id"]), str(org["id"])))["status"] == "pending"


# ============================================================================
# POST /requests/tasks/{task_id}/retry
# ============================================================================


class TestRetryTask:
    async def test_retry_failed_task_redirects(self, client, failed_task):
        req, task = failed_task
        resp = await client.post(
            f"/requests/tasks/{task['id']}/retry",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert f"/requests/{req['id']}" in resp.headers.get("location", "")

    async def test_retry_resets_task_to_pending(self, client, failed_task, db_pool, web_user):
        _req, task = failed_task
        _user, org, _token = web_user
        repo = RequestRepository(db_pool)

        await client.post(
            f"/requests/tasks/{task['id']}/retry",
            data=_csrf_data(client),
            follow_redirects=False,
        )

        updated = await repo.get_task(str(task["id"]), org_id=str(org["id"]))
        assert updated is not None
        assert updated["status"] == "pending"

    async def test_retry_non_failed_task_returns_409(self, client, request_with_task):
        """Only failed tasks can be retried."""
        _req, task = request_with_task
        resp = await client.post(
            f"/requests/tasks/{task['id']}/retry",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 409

    async def test_retry_no_csrf_fails(self, client, failed_task):
        _req, task = failed_task
        resp = await client.post(
            f"/requests/tasks/{task['id']}/retry",
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_retry_unauthenticated_redirects(self, db_pool, failed_task):
        _req, task = failed_task
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(
                f"/requests/tasks/{task['id']}/retry",
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")
