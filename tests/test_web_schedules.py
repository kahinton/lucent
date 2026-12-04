"""Integration tests for schedule web routes in web/routes.py.

Tests the HTML-serving endpoints:
- GET  /schedules              (list with filtering)
- GET  /schedules/{id}         (detail page)
- POST /schedules/{id}/toggle  (enable/disable)
- POST /schedules/{id}/delete  (remove schedule)
- POST /schedules/{id}/edit    (update fields)

Uses real DB sessions + CSRF tokens through the full ASGI stack.
"""

import json
from urllib.parse import urlencode
from uuid import uuid4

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
from lucent.db.definitions import DefinitionRepository
from lucent.db.schedules import ScheduleRepository

# Webhook secrets now require >= 32 chars with real entropy (the endpoint is
# unauthenticated, so the shared secret is the only credential).
WIZARD_WEBHOOK_SECRET = "wizard-a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"

# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def web_prefix(db_pool):
    """Unique prefix and cleanup for web schedule tests."""
    test_id = str(uuid4())[:8]
    prefix = f"test_websched_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
        # Clean schedules by org
        await conn.execute(
            "DELETE FROM schedules WHERE organization_id IN "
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
        await conn.execute(
            """DELETE FROM agent_skills
               WHERE agent_id IN (
                   SELECT id FROM agent_definitions
                   WHERE organization_id IN (SELECT id FROM organizations WHERE name LIKE $1)
               )
               OR skill_id IN (
                   SELECT id FROM skill_definitions
                   WHERE organization_id IN (SELECT id FROM organizations WHERE name LIKE $1)
               )""",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM agent_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM skill_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute("DELETE FROM users WHERE external_id LIKE $1", f"{prefix}%")
        await conn.execute("DELETE FROM organizations WHERE name LIKE $1", f"{prefix}%")


@pytest_asyncio.fixture
async def web_user(db_pool, web_prefix):
    """Create user + org for web tests and return (user, org, session_token).

    The org is entitled for both gated capabilities: the wizard and edit flows
    below accept sandbox placements, and the gate default-denies an
    organization created after migration 164 — a 409 there would mask the
    form behavior these tests are about.
    """
    from lucent.db import EntitlementRepository

    org_repo = OrganizationRepository(db_pool)
    org = await org_repo.create(name=f"{web_prefix}org")
    entitlements = EntitlementRepository(db_pool)
    for capability in ("custom_sandboxes", "managed_tools"):
        await entitlements.set_entitlement(
            str(org["id"]), capability, True, source="override"
        )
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
    csrf_token = "test-csrf-token-abc123"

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
        # Stash CSRF token for POST helpers
        c._csrf_token = csrf_token  # type: ignore[attr-defined]
        yield c


@pytest_asyncio.fixture
async def schedule(db_pool, web_user):
    """Create a test schedule and return it."""
    user, org, _token = web_user
    repo = ScheduleRepository(db_pool)
    return await repo.create_schedule(
        title="Web Test Schedule",
        org_id=str(org["id"]),
        schedule_type="interval",
        interval_seconds=3600,
        description="Hourly web test",
        agent_type="code",
        created_by=str(user["id"]),
            user_id=str(user["id"]),
    )


def _csrf_data(client: httpx.AsyncClient, extra: dict | None = None) -> dict:
    """Build form data dict with CSRF token included."""
    data = {CSRF_FIELD_NAME: client._csrf_token}  # type: ignore[attr-defined]
    if extra:
        data.update(extra)
    return data


# ============================================================================
# GET /schedules — list
# ============================================================================


class TestSchedulesList:
    async def test_list_returns_html(self, client, schedule):
        resp = await client.get("/schedules")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_list_contains_schedule_title(self, client, schedule):
        resp = await client.get("/schedules")
        assert "Web Test Schedule" in resp.text

    async def test_list_filter_by_status(self, client, schedule):
        resp = await client.get("/schedules", params={"status": "active"})
        assert resp.status_code == 200

    async def test_list_filter_by_enabled(self, client, schedule):
        resp = await client.get("/schedules", params={"enabled": "true"})
        assert resp.status_code == 200

    async def test_list_unauthenticated_redirects(self, db_pool):
        """No session cookie → redirect to login."""
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/schedules", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")

    async def test_workflows_alias_contains_schedule_title(self, client, schedule):
        resp = await client.get("/workflows")
        assert resp.status_code == 200
        assert "Workflows" in resp.text
        assert "Web Test Schedule" in resp.text

    async def test_user_cannot_list_or_open_another_users_workflow(
        self, client, schedule, db_pool, web_user, web_prefix
    ):
        _user, org, _token = web_user
        other_user = await UserRepository(db_pool).create(
            external_id=f"{web_prefix}other-user",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}other-user@test.com",
            display_name="Other User",
        )
        other_token = await create_session(db_pool, other_user["id"])
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={SESSION_COOKIE_NAME: other_token},
        ) as other_client:
            listing = await other_client.get("/workflows")
            detail = await other_client.get(f"/workflows/{schedule['id']}")

        assert listing.status_code == 200
        assert "Web Test Schedule" not in listing.text
        assert detail.status_code == 404

    async def test_owner_sees_daemon_workflow_but_not_another_humans_workflow(
        self, client, db_pool, web_user, web_prefix
    ):
        owner, org, _token = web_user
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE users SET role = 'owner' WHERE id = $1", owner["id"])
            daemon = await conn.fetchrow(
                """SELECT * FROM users
                   WHERE organization_id = $1
                     AND (role = 'daemon' OR external_id LIKE 'daemon-service:%')
                   LIMIT 1""",
                org["id"],
            )
        assert daemon is not None
        user_repo = UserRepository(db_pool)
        other_user = await user_repo.create(
            external_id=f"{web_prefix}other-human",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}other-human@test.com",
            display_name="Other Human",
        )
        repo = ScheduleRepository(db_pool)
        daemon_workflow = await repo.create_schedule(
            title="Daemon Workflow",
            org_id=str(org["id"]),
            schedule_type="manual",
            created_by=str(daemon["id"]),
            user_id=str(daemon["id"]),
        )
        human_workflow = await repo.create_schedule(
            title="Other Human Workflow",
            org_id=str(org["id"]),
            schedule_type="manual",
            created_by=str(other_user["id"]),
            user_id=str(other_user["id"]),
        )

        listing = await client.get("/workflows")
        daemon_detail = await client.get(f"/workflows/{daemon_workflow['id']}")
        human_detail = await client.get(f"/workflows/{human_workflow['id']}")

        assert listing.status_code == 200
        # Owner-scoped by construction (migration 177): neither the daemon's nor
        # another human's workflow is listed or openable. There is no
        # "Lucent's workflows" org-wide section any more.
        assert "Daemon Workflow" not in listing.text
        assert "Other Human Workflow" not in listing.text
        assert "Lucent's workflows" not in listing.text
        assert "Your workflows" not in listing.text
        assert daemon_detail.status_code == 404
        assert human_detail.status_code == 404


class TestWorkflowWizard:
    async def test_new_workflow_wizard_returns_html(self, client):
        resp = await client.get("/workflows/new")
        assert resp.status_code == 200
        assert "Workflow Wizard" in resp.text
        assert "Build workflows by conversation" in resp.text
        assert "Incoming webhook" in resp.text
        assert "Additional sandbox config JSON" in resp.text
        assert '"setup_commands": ["npm ci", "npm test"]' in resp.text
        assert "Describe the structured result the task must return" in resp.text
        assert '/static/chat-message-ui.css' in resp.text
        assert '/static/chat-message-ui.js' in resp.text

    async def test_workflow_assistant_uses_workflow_composer(self, client, db_pool, web_user):
        user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        workflow_composer = await repo.create_agent(
            name="workflow-composer",
            description="Workflow composer",
            content="# Workflow Composer",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
            status="active",
        )

        resp = await client.get("/workflows/new")

        assert resp.status_code == 200
        assert "Workflow Assistant" in resp.text
        assert "Choose a starting point" in resp.text
        assert "Weekly dependency review" in resp.text
        assert "Webhook" in resp.text
        assert f'data-agent-id="{workflow_composer["id"]}"' in resp.text
        assert "Ask for a draft first" in resp.text
        assert "LucentChatMessageUI.renderMarkdown" in resp.text
        assert "LucentChatMessageUI.appendToolCall" in resp.text
        assert "appendToolNote" not in resp.text

    async def test_wizard_creates_webhook_workflow(self, client, db_pool, web_user):
        _user, org, _token = web_user
        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Webhook wizard test",
                    "description": "Created by the workflow wizard",
                    "trigger_type": "webhook",
                    "webhook_secret": WIZARD_WEBHOOK_SECRET,
                    "request_title": "{event_summary} webhook",
                    "action_title": "Handle webhook",
                    "action_prompt": "Process the webhook payload and record outputs.",
                    "action_agent_type": "code",
                    "action_stage": "3",
                    "action_sandbox_config_json": json.dumps(
                        {"network_mode": "none", "memory_limit": "4g"}
                    ),
                    "action_repo_url": "https://github.com/example/hooks",
                    "action_timeout_seconds": "1200",
                    "action_reuse_sandbox": "true",
                    "action_commit_approved": "false",
                    "action_output_schema_json": json.dumps(
                        {"type": "object", "required": ["summary"]}
                    ),
                    "action_output_failure": "retry_then_fallback",
                    "action_output_retries": "2",
                    "review_instructions": "Confirm outputs are recorded.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/workflows/" in resp.headers.get("location", "")

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT title, trigger_type, schedule_type, actions, review_instructions,
                          webhook_secret_hash
                   FROM schedules
                   WHERE organization_id = $1 AND title = 'Webhook wizard test'""",
                org["id"],
            )
        assert row is not None
        assert row["trigger_type"] == "webhook"
        assert row["schedule_type"] == "webhook"
        assert row["webhook_secret_hash"]
        assert "Confirm outputs" in row["review_instructions"]
        action = row["actions"][0]
        assert action["sequence_order"] == 2
        assert action["sandbox_config"] == {
            "network_mode": "none",
            "memory_limit": "4g",
            "repo_url": "https://github.com/example/hooks",
            "timeout_seconds": 1200,
            "reuse_within_request": True,
        }
        assert action["output_contract"] == {
            "json_schema": {"type": "object", "required": ["summary"]},
            "on_failure": "retry_then_fallback",
            "max_retries": 2,
        }


# ============================================================================
# GET /schedules/{id} — detail
# ============================================================================


class TestScheduleDetail:
    async def test_run_history_uses_ten_items_per_page(self, client, schedule, monkeypatch):
        observed = {}

        async def list_runs(
            _self, schedule_id, *, limit, offset, org_id=None, user_id=None
        ):
            observed.update(schedule_id=schedule_id, limit=limit, offset=offset)
            return {"items": [], "total_count": 0}

        monkeypatch.setattr(ScheduleRepository, "list_runs", list_runs)

        resp = await client.get(f"/workflows/{schedule['id']}")

        assert resp.status_code == 200
        assert observed == {
            "schedule_id": str(schedule["id"]),
            "limit": 10,
            "offset": 0,
        }

    async def test_detail_represents_missing_task_stages(
        self, client, schedule, db_pool, web_user
    ):
        _user, org, _token = web_user
        await db_pool.execute(
            "UPDATE schedules SET actions = $1 WHERE id = $2",
            [
                {
                    "action_type": "task",
                    "title": "First",
                    "description": "Run first.",
                    "agent_type": "code",
                    "sequence_order": 0,
                },
                {
                    "action_type": "task",
                    "title": "Second",
                    "description": "Run second.",
                    "agent_type": "code",
                    "sequence_order": 1,
                },
                {
                    "action_type": "task",
                    "title": "Fourth",
                    "description": "Run fourth.",
                    "agent_type": "code",
                    "sequence_order": 3,
                },
            ],
            schedule["id"],
        )

        resp = await client.get(f"/workflows/{schedule['id']}")

        assert resp.status_code == 200
        assert "Stage 3" in resp.text
        assert "No tasks configured" in resp.text

    async def test_detail_returns_html(self, client, schedule):
        resp = await client.get(f"/schedules/{schedule['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_title(self, client, schedule):
        resp = await client.get(f"/schedules/{schedule['id']}")
        assert "Web Test Schedule" in resp.text

    async def test_detail_not_found(self, client):
        fake_id = str(uuid4())
        resp = await client.get(f"/schedules/{fake_id}")
        assert resp.status_code == 404

    async def test_workflow_detail_alias_shows_flow(self, client, schedule):
        resp = await client.get(f"/workflows/{schedule['id']}")
        assert resp.status_code == 200
        assert "Workflow flow" in resp.text
        assert "Steps" in resp.text
        assert "Save workflow" in resp.text
        assert "No unsaved changes" in resp.text


# ============================================================================
# POST /schedules/{id}/toggle
# ============================================================================


class TestScheduleToggle:
    async def test_toggle_disables(self, client, schedule):
        """Toggle an enabled schedule → disabled, redirects."""
        resp = await client.post(
            f"/schedules/{schedule['id']}/toggle",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_toggle_changes_state(self, client, schedule, db_pool, web_user):
        """After toggling, enabled state flips."""
        _user, org, _token = web_user
        repo = ScheduleRepository(db_pool)

        before = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert before is not None
        was_enabled = before["enabled"]

        await client.post(
            f"/schedules/{schedule['id']}/toggle",
            data=_csrf_data(client),
            follow_redirects=False,
        )

        after = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert after is not None
        assert after["enabled"] is not was_enabled

    async def test_toggle_not_found(self, client):
        fake_id = str(uuid4())
        resp = await client.post(
            f"/schedules/{fake_id}/toggle",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_toggle_no_csrf_fails(self, client, schedule):
        """Missing CSRF token → 403."""
        resp = await client.post(
            f"/schedules/{schedule['id']}/toggle",
            follow_redirects=False,
        )
        assert resp.status_code == 403


# ============================================================================
# POST /schedules/{id}/delete
# ============================================================================


class TestScheduleDelete:
    async def test_delete_redirects(self, client, schedule):
        resp = await client.post(
            f"/schedules/{schedule['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/schedules" in resp.headers.get("location", "")

    async def test_delete_removes_from_db(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        repo = ScheduleRepository(db_pool)

        await client.post(
            f"/schedules/{schedule['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )

        result = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert result is None

    async def test_delete_not_found(self, client):
        fake_id = str(uuid4())
        resp = await client.post(
            f"/schedules/{fake_id}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_delete_no_csrf_fails(self, client, schedule):
        resp = await client.post(
            f"/schedules/{schedule['id']}/delete",
            follow_redirects=False,
        )
        assert resp.status_code == 403


# ============================================================================
# POST /schedules/{id}/edit
# ============================================================================


class TestScheduleEdit:
    async def test_edit_visual_request_template(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        resp = await client.post(
            f"/workflows/{schedule['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "request_title": "Repeated request title",
                    "request_description": "Context included on every run.",
                    "dependency_policy": "permissive",
                },
            ),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        updated = await ScheduleRepository(db_pool).get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["request_template"]["title"] == "Repeated request title"
        assert updated["request_template"]["description"] == "Context included on every run."
        assert updated["request_template"]["dependency_policy"] == "permissive"

    async def test_edit_raw_json_can_override_visual_steps(
        self, client, schedule, db_pool, web_user
    ):
        _user, org, _token = web_user
        raw_actions = [
            {
                "action_type": "user_interaction",
                "title": "Ask for approval",
                "interaction_type": "question",
                "sequence_order": 0,
            }
        ]
        resp = await client.post(
            f"/workflows/{schedule['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "use_raw_json": "on",
                    "actions_json": json.dumps(raw_actions),
                    "action_title": "Ignored visual step",
                    "action_prompt": "This should not replace the raw action.",
                },
            ),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        updated = await ScheduleRepository(db_pool).get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["actions"] == raw_actions

    async def test_edit_visual_steps_updates_ordered_actions(
        self, client, schedule, db_pool, web_user
    ):
        _user, org, _token = web_user
        csrf_token = client._csrf_token  # type: ignore[attr-defined]
        resp = await client.post(
            f"/workflows/{schedule['id']}/edit",
            content=urlencode([
                (CSRF_FIELD_NAME, csrf_token),
                ("action_title", "Research changes"),
                ("action_title", "Implement changes"),
                ("action_prompt", "Find the relevant behavior."),
                ("action_prompt", "Apply and verify the change."),
                ("action_agent_type", "research"),
                ("action_agent_type", "code"),
                ("action_model", ""),
                ("action_model", ""),
                ("action_reasoning_effort", ""),
                ("action_reasoning_effort", ""),
                ("action_stage", "1"),
                ("action_stage", "1"),
                ("action_sandbox_template_id", ""),
                ("action_sandbox_template_id", ""),
                ("action_sandbox_config_json", "{}"),
                ("action_sandbox_config_json", ""),
                ("action_repo_url", "https://github.com/example/repo"),
                ("action_repo_url", ""),
                ("action_branch", "main"),
                ("action_branch", ""),
                ("action_timeout_seconds", "900"),
                ("action_timeout_seconds", ""),
                ("action_output_mode", "diff"),
                ("action_output_mode", ""),
                ("action_commit_approved", "false"),
                ("action_commit_approved", "false"),
                ("action_reuse_sandbox", "true"),
                ("action_reuse_sandbox", "false"),
                ("action_output_schema_json", json.dumps({"type": "object"})),
                ("action_output_schema_json", ""),
                ("action_output_failure", "fail"),
                ("action_output_failure", "fallback"),
                ("action_output_retries", "0"),
                ("action_output_retries", "1"),
                ("action_existing_json", json.dumps({"output_contract": {"on_failure": "fail"}})),
                ("action_existing_json", "{}"),
            ]),
            headers={"content-type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )

        assert resp.status_code == 303
        updated = await ScheduleRepository(db_pool).get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        actions = updated["actions"]
        assert [action["title"] for action in actions] == [
            "Research changes",
            "Implement changes",
        ]
        assert [action["sequence_order"] for action in actions] == [0, 0]
        assert actions[0]["sandbox_config"] == {
            "repo_url": "https://github.com/example/repo",
            "branch": "main",
            "timeout_seconds": 900,
            "output_mode": "diff",
            "reuse_within_request": True,
        }
        assert actions[0]["output_contract"] == {
            "json_schema": {"type": "object"},
            "on_failure": "fail",
            "max_retries": 0,
        }
        assert updated["agent_type"] == "research"

    async def test_edit_title(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        resp = await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client, {"title": "Updated Title"}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

        repo = ScheduleRepository(db_pool)
        updated = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["title"] == "Updated Title"

    async def test_edit_description(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client, {"description": "New description"}),
            follow_redirects=False,
        )
        repo = ScheduleRepository(db_pool)
        updated = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["description"] == "New description"

    async def test_edit_agent_type(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client, {"agent_type": "research"}),
            follow_redirects=False,
        )
        repo = ScheduleRepository(db_pool)
        updated = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["agent_type"] == "research"

    async def test_edit_prompt(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client, {"prompt": "Do weekly review"}),
            follow_redirects=False,
        )
        repo = ScheduleRepository(db_pool)
        updated = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["prompt"] == "Do weekly review"

    async def test_edit_interval_seconds(self, client, schedule, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client, {"interval_seconds": "7200"}),
            follow_redirects=False,
        )
        repo = ScheduleRepository(db_pool)
        updated = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["interval_seconds"] == 7200

    async def test_edit_invalid_interval_ignored(self, client, schedule, db_pool, web_user):
        """Non-numeric interval_seconds is silently ignored."""
        _user, org, _token = web_user
        await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client, {"interval_seconds": "not-a-number"}),
            follow_redirects=False,
        )
        repo = ScheduleRepository(db_pool)
        updated = await repo.get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        assert updated["interval_seconds"] == 3600  # unchanged

    async def test_edit_no_changes(self, client, schedule):
        """Submitting form with no actual changes still redirects OK."""
        resp = await client.post(
            f"/schedules/{schedule['id']}/edit",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_edit_not_found(self, client):
        fake_id = str(uuid4())
        resp = await client.post(
            f"/schedules/{fake_id}/edit",
            data=_csrf_data(client, {"title": "Ghost"}),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_edit_no_csrf_fails(self, client, schedule):
        resp = await client.post(
            f"/schedules/{schedule['id']}/edit",
            follow_redirects=False,
        )
        assert resp.status_code == 403


async def _schedule_clearances(db_pool, schedule_id):
    """Clearances filed on a schedule's auth id, as (type, principal_id, role)."""
    return await db_pool.fetch(
        """SELECT acl.principal_type, acl.principal_id, acl.role
           FROM auth_clearances acl
           JOIN schedules s ON s.auth_id = acl.auth_id
           WHERE s.id = $1
           ORDER BY acl.principal_type, acl.principal_id""",
        schedule_id,
    )


class TestScheduleAccess:
    """Grant management on the workflow/schedule detail page."""

    async def test_detail_shows_access_panel_for_creator(self, client, schedule):
        resp = await client.get(f"/schedules/{schedule['id']}")
        assert resp.status_code == 200
        assert "Share with organization" in resp.text
        assert "Add user" in resp.text
        assert "Access" in resp.text

    async def test_creator_grants_and_revokes_org_access(
        self, client, schedule, db_pool, web_user
    ):
        _user, org, _token = web_user

        resp = await client.post(
            f"/schedules/{schedule['id']}/access",
            data=_csrf_data(client, {"grantee_type": "organization"}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert f"/schedules/{schedule['id']}" in resp.headers.get("location", "")
        rows = await _schedule_clearances(db_pool, schedule["id"])
        assert (
            "org",
            org["id"],
            "read",
        ) in [(r["principal_type"], r["principal_id"], r["role"]) for r in rows]

        detail = await client.get(f"/schedules/{schedule['id']}")
        assert "Entire organization" in detail.text

        resp = await client.post(
            f"/schedules/{schedule['id']}/access/revoke",
            data=_csrf_data(client, {"grantee_type": "organization"}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        rows = await _schedule_clearances(db_pool, schedule["id"])
        assert [r["principal_type"] for r in rows if r["principal_type"] == "org"] == []

    async def test_creator_grants_user_write_access(
        self, client, schedule, db_pool, web_user, web_prefix
    ):
        user, org, _token = web_user
        other_user = await UserRepository(db_pool).create(
            external_id=f"{web_prefix}grant-user",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}grant-user@test.com",
            display_name="Grant User",
        )

        resp = await client.post(
            f"/schedules/{schedule['id']}/access",
            data=_csrf_data(
                client,
                {
                    "grantee_type": "user",
                    "grantee_id": str(other_user["id"]),
                    "role": "write",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        rows = await _schedule_clearances(db_pool, schedule["id"])
        matches = [
            r for r in rows
            if r["principal_type"] == "user"
            and r["principal_id"] == other_user["id"]
            and r["role"] == "write"
        ]
        assert len(matches) == 1

        revoked = await client.post(
            f"/schedules/{schedule['id']}/access/revoke",
            data=_csrf_data(
                client,
                {"grantee_type": "user", "grantee_id": str(other_user["id"])},
            ),
            follow_redirects=False,
        )
        assert revoked.status_code == 303
        rows = await _schedule_clearances(db_pool, schedule["id"])
        user_rows = [r for r in rows if r["principal_type"] == "user"]
        assert [r["principal_id"] for r in user_rows] == [user["id"]]

    async def test_invalid_role_falls_back_to_read(
        self, client, schedule, db_pool, web_user, web_prefix
    ):
        _user, org, _token = web_user
        other_user = await UserRepository(db_pool).create(
            external_id=f"{web_prefix}grant-user2",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}grant-user2@test.com",
            display_name="Grant User Two",
        )
        resp = await client.post(
            f"/schedules/{schedule['id']}/access",
            data=_csrf_data(
                client,
                {
                    "grantee_type": "user",
                    "grantee_id": str(other_user["id"]),
                    "role": "admin",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        rows = await _schedule_clearances(db_pool, schedule["id"])
        matches = [
            r for r in rows
            if r["principal_type"] == "user" and r["principal_id"] == other_user["id"]
        ]
        assert len(matches) == 1
        assert matches[0]["role"] == "read"

    async def test_unknown_grantee_returns_404(self, client, schedule):
        resp = await client.post(
            f"/schedules/{schedule['id']}/access",
            data=_csrf_data(
                client,
                {
                    "grantee_type": "user",
                    "grantee_id": str(uuid4()),
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_grant_no_csrf_fails(self, client, schedule):
        resp = await client.post(
            f"/schedules/{schedule['id']}/access",
            data={"grantee_type": "organization"},
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_org_grantee_member_can_view_but_not_manage(
        self, client, schedule, db_pool, web_user, web_prefix
    ):
        """Once the workflow is org-shared, other members can view the page,
        but the grant panel stays hidden and mutating access fails with 403."""
        user, org, _token = web_user
        other_user = await UserRepository(db_pool).create(
            external_id=f"{web_prefix}viewer",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}viewer@test.com",
            display_name="Viewer User",
        )
        other_token = await create_session(db_pool, other_user["id"])
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={SESSION_COOKIE_NAME: other_token},
        ) as other_client:
            before = await other_client.get(f"/schedules/{schedule['id']}")
            assert before.status_code == 404

            grant = await client.post(
                f"/schedules/{schedule['id']}/access",
                data=_csrf_data(client, {"grantee_type": "organization"}),
                follow_redirects=False,
            )
            assert grant.status_code == 303

            page = await other_client.get(f"/schedules/{schedule['id']}")
            assert page.status_code == 200
            assert page.text.count("Share with organization") == 0

            attempt = await other_client.post(
                f"/schedules/{schedule['id']}/access",
                data={
                    CSRF_FIELD_NAME: "test-csrf-token-abc123",
                    "grantee_type": "organization",
                },
                follow_redirects=False,
            )
            assert attempt.status_code == 403
        _ = user


class TestWorkflowWizardDecisionSteps:
    """Decision-step rows in the workflow wizard (agent 'decision-step')."""

    _DECISION_JSON = json.dumps(
        {
            "questions": [
                {
                    "name": "report_complete",
                    "type": "noul",
                    "instructions": "The prior step covered every item.",
                }
            ],
            "threshold_policy": {
                "questions": {"report_complete": {"min": 0.6}},
                "on_fail": "fail_task",
            },
        }
    )

    async def test_wizard_creates_decision_step(self, client, db_pool, web_user):
        _user, org, _token = web_user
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
                ON CONFLICT (name, organization_id) DO UPDATE SET status = 'active'
                """,
                org["id"],
                _user["id"],
            )

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard decision step",
                    "description": "Decision-step wizard flow",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_prompt": "Score the audit output.",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_config_json": self._DECISION_JSON,
                    "review_instructions": "Confirm the gate ran.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT actions FROM schedules
                   WHERE organization_id = $1 AND title = 'Wizard decision step'""",
                org["id"],
            )
        assert row is not None
        action = row["actions"][0]
        assert action["agent_type"] == "decision-step"
        assert action["decision_config"]["questions"][0]["name"] == "report_complete"

    async def test_wizard_rejects_decision_step_without_config(
        self, client, db_pool, web_user
    ):
        _user, org, _token = web_user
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
                ON CONFLICT (name, organization_id) DO UPDATE SET status = 'active'
                """,
                org["id"],
                _user["id"],
            )

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard decision missing config",
                    "description": "No decision JSON",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_agent_type": "decision-step",
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 422
        assert "decision-step" in resp.text

    async def test_wizard_edit_keeps_decision_config(self, client, db_pool, web_user):
        """Editing a workflow leaves an untouched decision config intact."""
        _user, org, _token = web_user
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
                ON CONFLICT (name, organization_id) DO UPDATE SET status = 'active'
                """,
                org["id"],
                _user["id"],
            )
        schedule = await ScheduleRepository(db_pool).create_schedule(
            title="Decision edit workflow",
            description="has a decision step",
            trigger_type="manual",
            schedule_type="manual",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            user_id=str(_user["id"]),
            review_instructions="Confirm.",
            actions=[
                {
                    "action_type": "task",
                    "title": "Gate the audit",
                    "description": "Score it.",
                    "agent_type": "decision-step",
                    "sequence_order": 0,
                    "decision_config": json.loads(self._DECISION_JSON),
                }
            ],
        )
        workflow_id = schedule["id"]
        existing = {
            "action_type": "task",
            "title": "Gate the audit",
            "description": "Score it.",
            "agent_type": "decision-step",
            "model": None,
            "reasoning_effort": None,
            "sequence_order": 0,
            "decision_config": json.loads(self._DECISION_JSON),
        }

        resp = await client.post(
            f"/workflows/{workflow_id}/edit",
            data=_csrf_data(
                client,
                {
                    "action_title": "Gate the audit",
                    "action_prompt": "Score it.",
                    "action_agent_type": "decision-step",
                    "action_model": "",
                    "action_reasoning_effort": "",
                    "action_stage": "1",
                    "action_existing_json": json.dumps(existing),
                    "action_sandbox_config_json": "{}",
                    "action_timeout_seconds": "",
                    "action_commit_approved": "false",
                    "action_reuse_sandbox": "false",
                    "action_output_schema_json": "",
                    # decision questions textarea intentionally left empty
                    "action_decision_config_json": "",
                },
            ),
            headers={"content-type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        updated = await ScheduleRepository(db_pool).get_schedule(
            str(workflow_id), str(org["id"]), user_id=str(_user["id"])
        )
        assert updated is not None
        actions = updated["actions"]
        if isinstance(actions, str):
            actions = json.loads(actions)
        assert actions[0]["agent_type"] == "decision-step"
        assert actions[0]["decision_config"]["questions"][0]["name"] == (
            "report_complete"
        )

    @staticmethod
    async def _seed_decision_agent(db_pool, org_id, user_id) -> None:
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
                ON CONFLICT (name, organization_id) DO UPDATE SET status = 'active'
                """,
                org_id,
                user_id,
            )

    async def test_wizard_builder_creates_structured_config(
        self, client, db_pool, web_user
    ):
        """Structured editor fields build the full decision_config document."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard structured decision",
                    "description": "Builder-field decision step",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_prompt": "Check the audit output.",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "2",
                    "decision_q_name": ["fulfilled", "category"],
                    "decision_q_type": ["noul", "choice"],
                    "decision_q_instructions": [
                        "Was the request fulfilled?",
                        "Pick the outcome category.",
                    ],
                    "decision_q_criteria": [
                        "",
                        "Fulfilled = delivered, all done\nEscalated = needs a human",
                    ],
                    "decision_q_min": ["0.7", ""],
                    "action_decision_on_fail": "fail_task",
                    "action_decision_state_json": "ticket = AUD-1",
                    "review_instructions": "Confirm the gate ran.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT actions FROM schedules
                   WHERE organization_id = $1 AND title = 'Wizard structured decision'""",
                org["id"],
            )
        assert row is not None
        config = row["actions"][0]["decision_config"]
        assert config["questions"] == [
            {
                "name": "fulfilled",
                "type": "noul",
                "instructions": "Was the request fulfilled?",
            },
            {
                "name": "category",
                "type": "choice",
                "instructions": "Pick the outcome category.",
                "criteria": {
                    "Fulfilled": "delivered, all done",
                    "Escalated": "needs a human",
                },
            },
        ]
        assert config["threshold_policy"] == {
            "questions": {"fulfilled": {"min": 0.7}},
            "on_fail": "fail_task",
        }
        assert config["state"] == {"ticket": "AUD-1"}

    async def test_wizard_builder_accepts_stop_flow_on_fail(
        self, client, db_pool, web_user
    ):
        """The builder's third failure action builds a valid threshold_policy."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard stop the flow",
                    "description": "Builder-field stop_flow decision step",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_prompt": "Check the audit output.",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["fulfilled"],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": ["Was the request fulfilled?"],
                    "decision_q_criteria": [""],
                    "decision_q_min": ["0.7"],
                    "action_decision_on_fail": "stop_flow",
                    "review_instructions": "Confirm the gate ran.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT actions FROM schedules
                   WHERE organization_id = $1 AND title = 'Wizard stop the flow'""",
                org["id"],
            )
        assert row is not None
        assert row["actions"][0]["decision_config"]["threshold_policy"] == {
            "questions": {"fulfilled": {"min": 0.7}},
            "on_fail": "stop_flow",
        }

    async def test_wizard_builder_score_question(self, client, db_pool, web_user):
        """Score criteria lines become an ordered level list; min is the level index."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard score question",
                    "description": "Score builder decision step",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Rate the audit",
                    "action_prompt": "Rate it.",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["quality"],
                    "decision_q_type": ["score"],
                    "decision_q_instructions": ["Rate the audit quality."],
                    "decision_q_criteria": ["low\nmedium\nhigh"],
                    "decision_q_min": ["2"],
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT actions FROM schedules
                   WHERE organization_id = $1 AND title = 'Wizard score question'""",
                org["id"],
            )
        assert row is not None
        config = row["actions"][0]["decision_config"]
        assert config["questions"][0]["criteria"] == ["low", "medium", "high"]
        assert config["threshold_policy"]["questions"] == {"quality": {"min": 2.0}}

    async def test_wizard_builder_blank_row_rejected(self, client, db_pool, web_user):
        """A decision step submitted with only the blank default row is a 422."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard blank decision row",
                    "description": "Nothing filled in",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": [""],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": [""],
                    "decision_q_criteria": [""],
                    "decision_q_min": [""],
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 422
        assert "at least" in resp.text and "Decision editor" in resp.text

    async def test_wizard_builder_choice_with_min_rejected(
        self, client, db_pool, web_user
    ):
        """A threshold on a choice question is rejected, naming question + step."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard choice threshold",
                    "description": "Choice with minimum",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Classify the request",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["category"],
                    "decision_q_type": ["choice"],
                    "decision_q_instructions": ["Pick a category."],
                    "decision_q_criteria": ["Yes = done\nNo = blocked"],
                    "decision_q_min": ["0.5"],
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 422
        assert "Step 1" in resp.text
        assert "category" in resp.text
        assert "choice" in resp.text

    async def test_wizard_builder_on_fail_without_min_rejected(
        self, client, db_pool, web_user
    ):
        """A failure action with no question minimum set is rejected."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard on fail without min",
                    "description": "Failure action without a minimum",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["fulfilled"],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": ["Was it fulfilled?"],
                    "decision_q_min": [""],
                    "action_decision_on_fail": "fail_task",
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 422
        assert "failure action" in resp.text and "minimum" in resp.text

    async def test_wizard_rejects_decision_fields_on_non_decision_agent(
        self, client, db_pool, web_user
    ):
        """Decision editor rows on a plain agent step are rejected."""
        _user, org, _token = web_user

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard decision on code agent",
                    "description": "Misplaced decision fields",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Regular step",
                    "action_prompt": "Do normal work.",
                    "action_agent_type": "code",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["fulfilled"],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": ["Was it fulfilled?"],
                    "decision_q_min": ["0.5"],
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 422
        assert "decision-step" in resp.text

    async def test_wizard_edit_round_trips_decision_editor(
        self, client, db_pool, web_user
    ):
        """The edit page hydrates the structured editor and saves changes."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])
        schedule = await ScheduleRepository(db_pool).create_schedule(
            title="Decision round trip",
            description="has a decision step",
            trigger_type="manual",
            schedule_type="manual",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            user_id=str(_user["id"]),
            review_instructions="Confirm.",
            actions=[
                {
                    "action_type": "task",
                    "title": "Gate the audit",
                    "description": "Score it.",
                    "agent_type": "decision-step",
                    "sequence_order": 0,
                    "decision_config": {
                        "questions": [
                            {
                                "name": "report_complete",
                                "type": "noul",
                                "instructions": "The prior step covered every item.",
                            }
                        ],
                        "threshold_policy": {
                            "questions": {"report_complete": {"min": 0.6}},
                            "on_fail": "fail_task",
                        },
                    },
                }
            ],
        )
        workflow_id = schedule["id"]

        page = await client.get(f"/workflows/{workflow_id}")
        assert page.status_code == 200
        # question row hydrated with its stored name and threshold
        assert 'value="report_complete"' in page.text
        assert 'value="0.6"' in page.text
        # read-only chip on the step summary
        assert "report_complete · noul" in page.text
        assert "fails below min 0.6" in page.text

        existing = {
            "action_type": "task",
            "title": "Gate the audit",
            "description": "Score it.",
            "agent_type": "decision-step",
            "model": None,
            "reasoning_effort": None,
            "sequence_order": 0,
            "decision_config": {
                "questions": [
                    {
                        "name": "report_complete",
                        "type": "noul",
                        "instructions": "The prior step covered every item.",
                    }
                ],
                "threshold_policy": {
                    "questions": {"report_complete": {"min": 0.6}},
                    "on_fail": "fail_task",
                },
            },
        }
        resp = await client.post(
            f"/workflows/{workflow_id}/edit",
            data=_csrf_data(
                client,
                {
                    "action_title": "Gate the audit",
                    "action_prompt": "Score it.",
                    "action_agent_type": "decision-step",
                    "action_model": "",
                    "action_reasoning_effort": "",
                    "action_stage": "1",
                    "action_existing_json": json.dumps(existing),
                    "action_sandbox_config_json": "{}",
                    "action_timeout_seconds": "",
                    "action_commit_approved": "false",
                    "action_reuse_sandbox": "false",
                    "action_output_schema_json": "",
                    "action_decision_q_count": "2",
                    "decision_q_name": ["report_complete", "escalated"],
                    "decision_q_type": ["noul", "choice"],
                    "decision_q_instructions": [
                        "The prior step covered every item.",
                        "Does the work need human escalation?",
                    ],
                    "decision_q_criteria": ["", "Yes = escalate\nNo = auto"],
                    "decision_q_min": ["0.8", ""],
                    "action_decision_on_fail": "fail_task",
                    "action_decision_state_json": "",
                    "action_decision_config_json": "",
                },
            ),
            headers={"content-type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        updated = await ScheduleRepository(db_pool).get_schedule(
            str(workflow_id), str(org["id"]), user_id=str(_user["id"])
        )
        actions = updated["actions"]
        if isinstance(actions, str):
            actions = json.loads(actions)
        config = actions[0]["decision_config"]
        assert [q["name"] for q in config["questions"]] == [
            "report_complete",
            "escalated",
        ]
        assert config["threshold_policy"]["questions"]["report_complete"] == {
            "min": 0.8
        }
        assert config["questions"][1]["criteria"] == {
            "Yes": "escalate",
            "No": "auto",
        }

    async def test_wizard_edit_clears_decision_config_when_agent_changes(
        self, client, db_pool, web_user
    ):
        """Switching a decision step to a plain agent drops its decision_config."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])
        schedule = await ScheduleRepository(db_pool).create_schedule(
            title="Decision agent switch",
            description="has a decision step",
            trigger_type="manual",
            schedule_type="manual",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            user_id=str(_user["id"]),
            review_instructions="Confirm.",
            actions=[
                {
                    "action_type": "task",
                    "title": "Gate the audit",
                    "description": "Score it.",
                    "agent_type": "decision-step",
                    "sequence_order": 0,
                    "decision_config": json.loads(self._DECISION_JSON),
                }
            ],
        )
        existing = {
            "action_type": "task",
            "title": "Gate the audit",
            "description": "Score it.",
            "agent_type": "decision-step",
            "sequence_order": 0,
            "decision_config": json.loads(self._DECISION_JSON),
        }

        resp = await client.post(
            f"/workflows/{schedule['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "action_title": "Gate the audit",
                    "action_prompt": "Score it.",
                    "action_agent_type": "code",
                    "action_model": "",
                    "action_reasoning_effort": "",
                    "action_stage": "1",
                    "action_existing_json": json.dumps(existing),
                    "action_sandbox_config_json": "{}",
                    "action_timeout_seconds": "",
                    "action_commit_approved": "false",
                    "action_reuse_sandbox": "false",
                    "action_output_schema_json": "",
                    "action_decision_q_count": "1",
                    "decision_q_name": [""],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": [""],
                    "decision_q_criteria": [""],
                    "decision_q_min": [""],
                    "action_decision_config_json": "",
                },
            ),
            headers={"content-type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        updated = await ScheduleRepository(db_pool).get_schedule(
            str(schedule["id"]), str(org["id"]), user_id=str(_user["id"])
        )
        actions = updated["actions"]
        if isinstance(actions, str):
            actions = json.loads(actions)
        assert actions[0]["agent_type"] == "code"
        assert not actions[0].get("decision_config")

    async def test_wizard_edit_rejects_chat_model_on_decision_step(
        self, client, db_pool, web_user
    ):
        """Decision steps validate their model override as a decision model."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])
        schedule = await ScheduleRepository(db_pool).create_schedule(
            title="Decision chat model",
            description="has a decision step",
            trigger_type="manual",
            schedule_type="manual",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            user_id=str(_user["id"]),
            review_instructions="Confirm.",
            actions=[
                {
                    "action_type": "task",
                    "title": "Gate the audit",
                    "description": "Score it.",
                    "agent_type": "decision-step",
                    "sequence_order": 0,
                    "decision_config": json.loads(self._DECISION_JSON),
                }
            ],
        )
        existing = {
            "action_type": "task",
            "title": "Gate the audit",
            "description": "Score it.",
            "agent_type": "decision-step",
            "sequence_order": 0,
            "decision_config": json.loads(self._DECISION_JSON),
        }

        resp = await client.post(
            f"/workflows/{schedule['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "action_title": "Gate the audit",
                    "action_prompt": "Score it.",
                    "action_agent_type": "decision-step",
                    "action_model": "gpt-4.1",
                    "action_reasoning_effort": "",
                    "action_stage": "1",
                    "action_existing_json": json.dumps(existing),
                    "action_sandbox_config_json": "{}",
                    "action_timeout_seconds": "",
                    "action_commit_approved": "false",
                    "action_reuse_sandbox": "false",
                    "action_output_schema_json": "",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["report_complete"],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": ["The prior step covered every item."],
                    "decision_q_criteria": [""],
                    "decision_q_min": ["0.6"],
                    "action_decision_config_json": "",
                },
            ),
            headers={"content-type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
        assert resp.status_code == 422
        assert "chat model" in resp.text

    async def test_wizard_raw_json_overrides_builder_rows(
        self, client, db_pool, web_user
    ):
        """Non-empty raw decision JSON wins over the structured editor fields."""
        _user, org, _token = web_user
        await self._seed_decision_agent(db_pool, org["id"], _user["id"])

        resp = await client.post(
            "/workflows/new",
            data=_csrf_data(
                client,
                {
                    "title": "Wizard raw json wins",
                    "description": "Raw JSON precedence",
                    "trigger_type": "manual",
                    "request_title": "Wizard decision run",
                    "action_title": "Gate the audit",
                    "action_prompt": "Check the audit output.",
                    "action_agent_type": "decision-step",
                    "action_stage": "1",
                    "action_decision_q_count": "1",
                    "decision_q_name": ["wrong_name"],
                    "decision_q_type": ["noul"],
                    "decision_q_instructions": ["Ignored filler."],
                    "decision_q_min": [""],
                    "action_decision_config_json": self._DECISION_JSON,
                    "review_instructions": "Confirm.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text if resp.status_code != 303 else ""

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT actions FROM schedules
                   WHERE organization_id = $1 AND title = 'Wizard raw json wins'""",
                org["id"],
            )
        assert row is not None
        config = row["actions"][0]["decision_config"]
        assert [q["name"] for q in config["questions"]] == ["report_complete"]


# ============================================================================
# Workflow list UI — search, trigger/state filters, and empty state
# ============================================================================


class TestWorkflowListFilters:
    async def test_list_has_search_and_filter_controls(self, client, schedule):
        resp = await client.get("/workflows")

        assert resp.status_code == 200
        assert '<form method="GET" action="/workflows"' in resp.text
        assert 'name="q"' in resp.text
        assert 'id="workflow-state"' in resp.text
        assert 'id="workflow-trigger"' in resp.text

    async def test_summary_cards_replaced_by_strip(self, client, schedule):
        """The six big summary tiles are gone; counts live in one quiet strip."""
        resp = await client.get("/workflows")

        assert "DUE NOW" not in resp.text
        assert "uppercase tracking-wider\">Webhooks" not in resp.text
        # The strip links each count back into the filtered list.
        assert "status=active" in resp.text

    async def test_search_matches_title(self, client, schedule, db_pool, web_user, web_prefix):
        user, org, _token = web_user
        repo = ScheduleRepository(db_pool)
        other = await repo.create_schedule(
            title=f"{web_prefix}Unrelated Payroll Job",
            org_id=str(org["id"]),
            schedule_type="manual",
            created_by=str(user["id"]),
            user_id=str(user["id"]),
        )

        resp = await client.get("/workflows", params={"q": "Web Test Schedule"})

        assert resp.status_code == 200
        assert "Web Test Schedule" in resp.text
        assert other["title"] not in resp.text

    async def test_search_wildcards_are_escaped(self, client, schedule):
        """A literal '%' must not turn the search into match-everything."""
        resp = await client.get("/workflows", params={"q": "%"})

        assert resp.status_code == 200
        assert "Web Test Schedule" not in resp.text
        assert "No workflows match those filters" in resp.text

    async def test_paused_filter_maps_to_disabled(self, client, schedule, db_pool, web_user, web_prefix):
        """'Paused' is enabled=false, not a status value.

        The old UI filtered `status='paused'`, which matched nothing because a
        paused workflow keeps status 'active'. Assert the real column is used.
        """
        user, org, _token = web_user
        repo = ScheduleRepository(db_pool)
        paused = await repo.create_schedule(
            title=f"{web_prefix}Paused Candidate",
            org_id=str(org["id"]),
            schedule_type="manual",
            created_by=str(user["id"]),
            user_id=str(user["id"]),
        )
        await repo.update_schedule(
            str(paused["id"]), str(org["id"]),
            user_id=str(user["id"]), enabled=False,
        )

        resp = await client.get("/workflows", params={"status": "paused"})

        assert resp.status_code == 200
        assert paused["title"] in resp.text

    async def test_trigger_filter_narrows_results(self, client, schedule, db_pool, web_user, web_prefix):
        user, org, _token = web_user
        repo = ScheduleRepository(db_pool)
        hook = await repo.create_schedule(
            title=f"{web_prefix}Webhook Hooked",
            org_id=str(org["id"]),
            schedule_type="manual",
            trigger_type="webhook",
            created_by=str(user["id"]),
            user_id=str(user["id"]),
        )

        resp = await client.get("/workflows", params={"trigger": "webhook"})

        assert resp.status_code == 200
        assert hook["title"] in resp.text
        assert "Web Test Schedule" not in resp.text

    async def test_empty_state_distinguishes_filters_from_no_workflows(self, client, schedule):
        resp = await client.get("/workflows", params={"q": "zzz-definitely-not-a-workflow"})

        assert "No workflows match those filters" in resp.text
        assert "No workflows yet" not in resp.text


# ============================================================================
# _annotate_workflow_execution — script tool access
# ============================================================================


class TestAnnotateWorkflowExecution:
    def test_script_action_exposes_tool_access_summary(self):
        from lucent.web.routes.schedules import _annotate_workflow_execution

        sched = {
            "actions": [
                {
                    "action_type": "task",
                    "task_kind": "script",
                    "execution_config": {
                        "source": "inline",
                        "script": "print(1)",
                        "tool_access": {
                            "tools": ["search_memories"],
                            "allow_writes": False,
                        },
                    },
                }
            ]
        }

        _annotate_workflow_execution(sched)

        assert sched["actions"][0]["tool_access_summary"] == {
            "declared": True,
            "tools": ["search_memories"],
            "allow_writes": False,
        }

    def test_agent_action_has_no_tool_access_summary(self):
        from lucent.web.routes.schedules import _annotate_workflow_execution

        sched = {"actions": [{"action_type": "task", "agent_type": "code"}]}

        _annotate_workflow_execution(sched)

        assert "tool_access_summary" not in sched["actions"][0]
