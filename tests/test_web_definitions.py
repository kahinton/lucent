"""Integration tests for definition web routes in web/routes.py.

Tests the HTML-serving endpoints:
- GET  /definitions                              (list with tabs)
- GET  /definitions/agents/{id}                  (agent detail)
- GET  /definitions/skills/{id}                  (skill detail)
- GET  /definitions/hooks/{id}                   (hook detail)
- GET  /definitions/mcp-servers/{id}             (MCP server detail)
- POST /definitions/agents/create                (create agent)
- POST /definitions/agents/{id}/update           (update agent)
- POST /definitions/agents/{id}/delete           (delete agent)
- POST /definitions/agents/{id}/approve          (approve agent)
- POST /definitions/agents/{id}/reject           (reject agent)
- POST /definitions/skills/create                (create skill)
- POST /definitions/skills/{id}/update           (update skill)
- POST /definitions/skills/{id}/delete           (delete skill)
- POST /definitions/skills/{id}/approve          (approve skill)
- POST /definitions/skills/{id}/reject           (reject skill)
- POST /definitions/hooks/create                 (create hook)
- POST /definitions/hooks/{id}/update            (update hook)
- POST /definitions/hooks/{id}/delete            (delete hook)
- POST /definitions/hooks/{id}/approve           (approve hook)
- POST /definitions/hooks/{id}/reject            (reject hook)
- POST /definitions/mcp-servers/create           (create MCP server)
- POST /definitions/mcp-servers/{id}/update      (update MCP server)
- POST /definitions/mcp-servers/{id}/delete      (delete MCP server)
- POST /definitions/mcp-servers/{id}/approve     (approve MCP server)
- POST /definitions/mcp-servers/{id}/reject      (reject MCP server)
- POST /definitions/agents/{id}/grant-skill      (grant skill to agent)
- POST /definitions/agents/{id}/revoke-skill/{s} (revoke skill)
- POST /definitions/agents/{id}/grant-mcp        (grant MCP to agent)
- POST /definitions/agents/{id}/revoke-mcp/{s}   (revoke MCP)
- POST /definitions/agents/{id}/grant-hook       (grant hook to agent)
- POST /definitions/agents/{id}/revoke-hook/{s}  (revoke hook)
- POST /definitions/agents/{id}/mcp-tools/{s}    (update tool grants)

Uses real DB sessions + CSRF tokens through the full ASGI stack.
"""

import re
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

# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def web_prefix(db_pool):
    """Unique prefix and cleanup for web definition tests."""
    test_id = str(uuid4())[:8]
    prefix = f"test_webdef_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
        # Clean grants first (FK constraints)
        await conn.execute(
            "DELETE FROM agent_skills WHERE agent_id IN "
            "(SELECT id FROM agent_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM agent_mcp_servers WHERE agent_id IN "
            "(SELECT id FROM agent_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM agent_hooks WHERE agent_id IN "
            "(SELECT id FROM agent_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM agent_hooks WHERE hook_id IN "
            "(SELECT id FROM hook_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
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
        await conn.execute(
            "DELETE FROM mcp_server_configs WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM hook_definitions WHERE organization_id IN "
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
        role="admin",
    )
    token = await create_session(db_pool, user["id"])
    return user, org, token


@pytest_asyncio.fixture
async def client(db_pool, web_user):
    """httpx client with session + CSRF cookies pre-set."""
    _user, _org, session_token = web_user
    csrf_token = "test-csrf-token-def123"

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
async def agent_def(db_pool, web_user):
    """Create a test agent definition."""
    _user, org, _token = web_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_agent(
        name="Test Agent",
        description="A test agent",
        content="# Test Agent\nDoes testing.",
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def skill_def(db_pool, web_user):
    """Create a test skill definition."""
    _user, org, _token = web_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_skill(
        name="Test Skill",
        description="A test skill",
        content="# Test Skill\nDoes testing.",
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def mcp_def(db_pool, web_user):
    """Create a test MCP server definition."""
    _user, org, _token = web_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_mcp_server(
        name="Test MCP",
        description="A test MCP server",
        server_type="http",
        url="http://localhost:9999",
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def managed_tool_def(db_pool, web_user):
    """Create a test custom tool definition."""
    _user, org, _token = web_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_managed_tool(
        name="Test Custom Tool",
        description="A test custom tool",
        source_code="def handler(args):\n    return {'ok': True}",
        input_schema={"type": "object", "properties": {}},
        network_policy={"network_mode": "none", "allowed_hosts": []},
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def hook_def(db_pool, web_user):
    """Create a test hook definition."""
    _user, org, _token = web_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_hook(
        name="Test Hook",
        description="A test hook",
        trigger_event="tool_call",
        action_type="static_context",
        content="Test hook context",
        config={"tool_names": ["read_file"], "require_file_reference": True},
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


def _csrf_data(client: httpx.AsyncClient, extra: dict | None = None) -> dict:
    """Build form data dict with CSRF token included."""
    data = {CSRF_FIELD_NAME: client._csrf_token}  # type: ignore[attr-defined]
    if extra:
        data.update(extra)
    return data


# ============================================================================
# GET /definitions — list
# ============================================================================


class TestDefinitionsList:
    async def test_list_returns_html(self, client, agent_def):
        resp = await client.get("/definitions")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_list_contains_agent_name(self, client, agent_def):
        resp = await client.get("/definitions", params={"tab": "agents"})
        assert "Test Agent" in resp.text
        assert "Agent Composer" in resp.text
        assert "Agents" in resp.text
        assert "Me (" in resp.text
        assert "⚠ Entire Organization — shared with everyone" in resp.text
        assert "Entire Organization makes this definition readable and usable" in resp.text

    async def test_default_list_opens_agent_wizard_tab(self, client, agent_def):
        resp = await client.get("/definitions")

        assert resp.status_code == 200
        assert "Agent Composer" in resp.text
        assert "Agent Wizard" in resp.text
        assert "Build agents by conversation" in resp.text
        assert "lg:grid-cols" not in resp.text
        assert "Test Agent" not in resp.text

    async def test_agent_wizard_alias_opens_composer_tab(self, client, agent_def):
        resp = await client.get("/definitions", params={"tab": "agent-wizard"})

        assert resp.status_code == 200
        assert "Agent Wizard Chat" in resp.text
        assert "Test Agent" not in resp.text

    async def test_list_shows_org_shared_owner_badge(self, client, db_pool, web_user):
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        await repo.create_agent(
            name="Org Shared Agent",
            description="Shared with everyone",
            content="# Org Shared Agent",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            shared_with_org=True,
        )

        resp = await client.get("/definitions", params={"tab": "agents"})

        assert resp.status_code == 200
        assert "Org Shared Agent" in resp.text
        assert "Shared with org" in resp.text

    async def test_list_tab_agents(self, client, agent_def):
        resp = await client.get("/definitions", params={"tab": "agents"})
        assert resp.status_code == 200
        assert "Agents bring capabilities together" in resp.text
        assert "its instructions establish the goal" in resp.text
        assert "grant the tools, external providers, and hooks the agent needs to act" in resp.text

    async def test_list_tab_skills_explains_reusable_expertise(self, client, skill_def):
        resp = await client.get("/definitions", params={"tab": "skills"})

        assert resp.status_code == 200
        assert "Skills give agents reusable expertise" in resp.text
        assert "specialist context, or quality standard" in resp.text
        assert "updating the skill improves the shared method everywhere" in resp.text

    async def test_agent_composer_chat_uses_definition_engineer(self, client, db_pool, web_user):
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        definition_engineer = await repo.create_agent(
            name="definition-engineer",
            description="Definition composer",
            content="# Definition Engineer",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            status="active",
        )

        resp = await client.get("/definitions", params={"tab": "composer"})

        assert resp.status_code == 200
        assert "Agent Wizard Chat" in resp.text
        assert "Choose a starting point" in resp.text
        assert "Functional agent" in resp.text
        assert "Persona agent" in resp.text
        assert "Hybrid agent" in resp.text
        assert "Starter prompts" in resp.text
        assert "Calm mentor persona" in resp.text
        assert "Definition Engineer Chat" not in resp.text
        assert "definition-engineer" not in resp.text
        assert f'data-agent-id="{definition_engineer["id"]}"' in resp.text
        assert "Created proposals appear in the Pending tab" in resp.text
        assert '/static/chat-message-ui.css' in resp.text
        assert '/static/chat-message-ui.js' in resp.text
        assert "LucentChatMessageUI.renderMarkdown" in resp.text
        assert "LucentChatMessageUI.appendToolCall" in resp.text
        assert "appendToolNote" not in resp.text

    async def test_new_agent_button_uses_nonce_backed_script(self, client):
        resp = await client.get("/definitions", params={"tab": "agents"})

        assert resp.status_code == 200
        assert 'id="open-create-agent-modal"' in resp.text
        assert 'class="create-agent-close' in resp.text
        assert 'name="agent_kind"' in resp.text
        assert "Persona — provides a consistent voice" in resp.text
        assert "onclick=\"document.getElementById('create-agent-modal')" not in resp.text

    async def test_list_tab_skills(self, client, skill_def):
        resp = await client.get("/definitions", params={"tab": "skills"})
        assert resp.status_code == 200

    async def test_skill_search_filters_before_pagination(self, db_pool, web_user):
        user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        for idx in range(30):
            await repo.create_skill(
                name=f"AAA Pagination Filler {idx:02d}",
                description="Filler skill that should not match the target query",
                content="# Filler skill",
                org_id=str(org["id"]),
                created_by=str(user["id"]),
                status="active",
            )
        await repo.create_skill(
            name="ZZZ Needle Skill",
            description="Unique skill found by search after the first page",
            content="# needle-skill-content",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
            status="active",
        )

        result = await repo.list_skills(
            str(org["id"]),
            status="active",
            search="Needle",
            limit=1,
            offset=0,
            requester_user_id=str(user["id"]),
            requester_role="owner",
        )

        assert result["total_count"] == 1
        assert [skill["name"] for skill in result["items"]] == ["ZZZ Needle Skill"]
        assert result["has_more"] is False

    async def test_sidebar_agent_composer_badge_counts_pending_definitions(
        self, client, db_pool, web_user, web_prefix
    ):
        user, org, _token = web_user
        other_user = await UserRepository(db_pool).create(
            external_id=f"{web_prefix}other_user",
            provider="local",
            organization_id=org["id"],
            email=f"{web_prefix}other@test.com",
            display_name="Other Definition User",
        )
        other_token = await create_session(db_pool, other_user["id"])
        from lucent.daemon_identity import ensure_daemon_service_user

        async with db_pool.acquire() as conn:
            daemon_user = await ensure_daemon_service_user(conn, str(org["id"]))

        repo = DefinitionRepository(db_pool)
        own_proposal = await repo.create_skill(
            name="Admin Owned Proposal",
            description="Needs approval",
            content="# Admin Owned Proposal",
            org_id=str(org["id"]),
            created_by=str(user["id"]),
        )
        other_proposal = await repo.create_skill(
            name="Member Owned Proposal",
            description="Belongs only to the member",
            content="# Member Owned Proposal",
            org_id=str(org["id"]),
            created_by=str(other_user["id"]),
        )
        daemon_proposal = await repo.create_skill(
            name="Daemon System Proposal",
            description="Visible only to admins and owners",
            content="# Daemon System Proposal",
            org_id=str(org["id"]),
            created_by=str(daemon_user["id"]),
        )

        resp = await client.get("/definitions", params={"tab": "proposals"})

        assert resp.status_code == 200
        assert 'title="Definition proposals awaiting review"' in resp.text
        assert re.search(
            r'title="Definition proposals awaiting review"[^>]*>\s*3\s*</span>',
            resp.text,
        )
        assert "Admin Owned Proposal" in resp.text
        assert "Daemon System Proposal" in resp.text
        assert "Member Owned Proposal" in resp.text

        chat_resp = await client.get("/chat")
        assert chat_resp.status_code == 200
        assert 'id="agent-composer-nav-link"' in chat_resp.text
        assert re.search(
            r'title="Definition proposals awaiting review"[^>]*>\s*3\s*</span>',
            chat_resp.text,
        )

        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={SESSION_COOKIE_NAME: other_token},
        ) as other_client:
            member_resp = await other_client.get(
                "/definitions", params={"tab": "proposals"}
            )
            assert member_resp.status_code == 200
            assert re.search(
                r'title="Definition proposals awaiting review"[^>]*>\s*1\s*</span>',
                member_resp.text,
            )
            assert "Member Owned Proposal" in member_resp.text
            assert "Admin Owned Proposal" not in member_resp.text
            assert "Daemon System Proposal" not in member_resp.text

            for hidden_proposal in (own_proposal, daemon_proposal):
                detail = await other_client.get(
                    f"/definitions/skills/{hidden_proposal['id']}"
                )
                assert detail.status_code == 404

            own_detail = await other_client.get(
                f"/definitions/skills/{other_proposal['id']}"
            )
            assert own_detail.status_code == 200

    async def test_list_tab_mcp(self, client, mcp_def):
        resp = await client.get("/definitions", params={"tab": "mcp"})
        assert resp.status_code == 200
        assert "Tools are capabilities agents can call" in resp.text
        assert "External tool providers" in resp.text
        assert "Test MCP" in resp.text
        assert 'href="/definitions?tab=mcp' not in resp.text

    async def test_list_tab_tools_combines_custom_tools_and_providers(
        self, client, mcp_def, managed_tool_def
    ):
        resp = await client.get("/definitions", params={"tab": "tools"})
        assert resp.status_code == 200
        assert "Custom tools" in resp.text
        assert "External tool providers" in resp.text
        assert "+ New Custom Tool" in resp.text
        assert "+ Connect Tool Provider" in resp.text
        assert "Test Custom Tool" in resp.text
        assert "Test MCP" in resp.text
        assert "network: none" in resp.text
        assert 'id="open-create-mcp-modal"' in resp.text
        assert "onclick=\"document.getElementById('create-mcp-modal')" not in resp.text

    async def test_list_tab_hooks(self, client, hook_def):
        resp = await client.get("/definitions", params={"tab": "hooks"})
        assert resp.status_code == 200
        assert "Test Hook" in resp.text

    async def test_hooks_tab_explains_builtin_memory_hook(self, client, db_pool, web_user):
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        await repo.sync_built_in_hooks(str(org["id"]))

        resp = await client.get("/definitions", params={"tab": "hooks"})

        assert resp.status_code == 200
        assert "Hooks are safe agent middleware" in resp.text
        assert "default on all agents" in resp.text
        assert "carry relevant knowledge into the work they do" in resp.text
        assert "relevant repo knowledge" not in resp.text
        assert "Finds accessible memories related to those file paths" in resp.text
        assert "command — run a shell command or script" in resp.text
        assert "JSON on stdin" in resp.text
        assert "before_model_call — before the model is called" in resp.text
        assert "after_tool_call — after a tool returns" in resp.text

    async def test_new_hook_button_uses_nonce_backed_script(self, client):
        resp = await client.get("/definitions", params={"tab": "hooks"})

        assert resp.status_code == 200
        assert 'id="open-create-hook-modal"' in resp.text
        assert "onclick=\"document.getElementById('create-hook-modal')" not in resp.text

    async def test_list_unauthenticated_redirects(self, db_pool):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/definitions", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")


# ============================================================================
# GET /definitions/agents/{id} — agent detail
# ============================================================================


class TestAgentDetail:
    async def test_detail_returns_html(self, client, agent_def):
        resp = await client.get(f"/definitions/agents/{agent_def['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_name(self, client, agent_def):
        resp = await client.get(f"/definitions/agents/{agent_def['id']}")
        assert "Test Agent" in resp.text

    async def test_detail_capability_grants_keep_actions_visible(
        self, client, agent_def, skill_def, db_pool, web_user
    ):
        user, org, _token = web_user
        await DefinitionRepository(db_pool).approve_skill(
            str(skill_def["id"]), str(org["id"]), str(user["id"])
        )
        resp = await client.get(f"/definitions/agents/{agent_def['id']}")

        assert 'grid-cols-1 xl:grid-cols-2 gap-4 mb-6' in resp.text
        assert 'action="/definitions/agents/' in resp.text
        assert 'grant-skill" class="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-2"' in resp.text
        assert 'min-w-0 w-full px-2 py-1.5 border border-gray-300 rounded-md text-sm' in resp.text
        assert 'shrink-0 px-3 py-1.5 text-sm bg-blue-50 text-blue-700' in resp.text

    async def test_detail_edit_modal_controls_are_csp_safe(self, client, agent_def):
        resp = await client.get(f"/definitions/agents/{agent_def['id']}")

        assert 'id="edit-definition-btn"' in resp.text
        assert 'class="js-close-edit-modal' in resp.text
        assert 'class="js-confirm-delete"' in resp.text
        assert "Me (" in resp.text
        assert "⚠ Entire Organization — shared with everyone" in resp.text
        assert "Entire Organization makes this agent readable and usable" in resp.text
        assert 'onclick="document.getElementById(\'edit-modal\')' not in resp.text
        assert 'onsubmit="return confirm(\'Delete this agent?' not in resp.text

    async def test_detail_not_found(self, client):
        resp = await client.get(f"/definitions/agents/{uuid4()}")
        assert resp.status_code == 404


# ============================================================================
# GET /definitions/skills/{id} — skill detail
# ============================================================================


class TestSkillDetail:
    async def test_detail_returns_html(self, client, skill_def):
        resp = await client.get(f"/definitions/skills/{skill_def['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_name(self, client, skill_def):
        resp = await client.get(f"/definitions/skills/{skill_def['id']}")
        assert "Test Skill" in resp.text

    async def test_detail_not_found(self, client):
        resp = await client.get(f"/definitions/skills/{uuid4()}")
        assert resp.status_code == 404


# ============================================================================
# GET /definitions/mcp-servers/{id} — MCP server detail
# ============================================================================


class TestMcpServerDetail:
    async def test_detail_returns_html(self, client, mcp_def):
        resp = await client.get(f"/definitions/mcp-servers/{mcp_def['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_name(self, client, mcp_def):
        resp = await client.get(f"/definitions/mcp-servers/{mcp_def['id']}")
        assert "Test MCP" in resp.text

    async def test_detail_not_found(self, client):
        resp = await client.get(f"/definitions/mcp-servers/{uuid4()}")
        assert resp.status_code == 404


# ============================================================================
# GET /definitions/hooks/{id} — hook detail
# ============================================================================


class TestHookDetail:
    async def test_detail_returns_html(self, client, hook_def):
        resp = await client.get(f"/definitions/hooks/{hook_def['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_name_and_config(self, client, hook_def):
        resp = await client.get(f"/definitions/hooks/{hook_def['id']}")
        assert "Test Hook" in resp.text
        assert "static_context" in resp.text
        assert "read_file" in resp.text

    async def test_builtin_memory_hook_detail_explains_behavior(self, client, db_pool, web_user):
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        await repo.sync_built_in_hooks(str(org["id"]))
        result = await repo.list_hooks(str(org["id"]), status="active")
        hook = next(h for h in result["items"] if h["name"] == "file-memory-lookup")

        resp = await client.get(f"/definitions/hooks/{hook['id']}")

        assert resp.status_code == 200
        assert "Default memory hook" in resp.text
        assert "Watches file-related tool calls" in resp.text
        assert "Searches accessible memories" in resp.text
        assert "custom approved command hooks can" in resp.text

    async def test_detail_not_found(self, client):
        resp = await client.get(f"/definitions/hooks/{uuid4()}")
        assert resp.status_code == 404


# ============================================================================
# POST /definitions/agents/create
# ============================================================================


class TestAgentCreate:
    async def test_create_redirects(self, client):
        resp = await client.post(
            "/definitions/agents/create",
            data=_csrf_data(
                client,
                {
                    "name": "Created Agent",
                    "description": "Created via test",
                    "content": "# Created\nContent here.",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/definitions" in resp.headers["location"]

    async def test_create_persists(self, client, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            "/definitions/agents/create",
            data=_csrf_data(
                client,
                {
                    "name": "Persisted Agent",
                    "description": "Check persistence",
                    "content": "# Persisted",
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        result = await repo.list_agents(str(org["id"]))
        agents = result["items"] if isinstance(result, dict) else result
        persisted = next(a for a in agents if a["name"] == "Persisted Agent")
        assert persisted["proposal_evidence"]["agent_kind"] == "functional"

    async def test_create_persists_persona_kind(self, client, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            "/definitions/agents/create",
            data=_csrf_data(
                client,
                {
                    "name": "Kind Tagged Agent",
                    "description": "Check agent kind",
                    "agent_kind": "persona",
                    "content": "# Kind Tagged Agent",
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        result = await repo.list_agents(str(org["id"]))
        agent = next(a for a in result["items"] if a["name"] == "Kind Tagged Agent")

        assert agent["proposal_evidence"]["agent_kind"] == "persona"

        list_resp = await client.get("/definitions", params={"tab": "agents"})
        assert "Kind Tagged Agent" in list_resp.text
        assert "persona" in list_resp.text

        detail_resp = await client.get(f"/definitions/agents/{agent['id']}")
        assert "persona" in detail_resp.text

    async def test_create_can_share_with_org(self, client, db_pool, web_user):
        _user, org, _token = web_user
        resp = await client.post(
            "/definitions/agents/create",
            data=_csrf_data(
                client,
                {
                    "name": "Org Owned Agent",
                    "description": "Shared org owner",
                    "content": "# Org Owned",
                    "owner_scope": "org",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303

        repo = DefinitionRepository(db_pool)
        result = await repo.list_agents(str(org["id"]))
        agent = next(a for a in result["items"] if a["name"] == "Org Owned Agent")
        assert agent["owner_user_id"] is None
        assert agent["owner_group_id"] is None

    async def test_create_no_csrf_fails(self, client):
        resp = await client.post(
            "/definitions/agents/create",
            data={"name": "No CSRF", "description": "x", "content": "x"},
        )
        assert resp.status_code in (403, 400)


# ============================================================================
# POST /definitions/agents/{id}/update
# ============================================================================


class TestAgentUpdate:
    async def test_update_redirects(self, client, agent_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Updated Agent",
                    "description": "Updated desc",
                    "content": "# Updated",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert f"/definitions/agents/{agent_def['id']}" in resp.headers["location"]

    async def test_update_persists(self, client, agent_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/agents/{agent_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Renamed Agent",
                    "description": "New desc",
                    "content": "# New content",
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        agent = await repo.get_agent(str(agent_def["id"]), str(org["id"]))
        assert agent["name"] == "Renamed Agent"

    async def test_update_can_change_to_org_shared(self, client, agent_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/agents/{agent_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Shared Agent",
                    "description": "Now shared",
                    "content": "# Shared",
                    "owner_scope": "org",
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        agent = await repo.get_agent(str(agent_def["id"]), str(org["id"]))
        assert agent["owner_user_id"] is None
        assert agent["owner_group_id"] is None


# ============================================================================
# POST /definitions/agents/{id}/delete
# ============================================================================


class TestAgentDelete:
    async def test_delete_redirects(self, client, agent_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/definitions" in resp.headers["location"]

    async def test_delete_removes(self, client, agent_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/agents/{agent_def['id']}/delete",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        agent = await repo.get_agent(str(agent_def["id"]), str(org["id"]))
        assert agent is None


# ============================================================================
# POST /definitions/agents/{id}/approve & reject
# ============================================================================


class TestAgentApproveReject:
    async def test_approve_redirects(self, client, agent_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/approve",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/definitions" in resp.headers["location"]

    async def test_approve_changes_status(self, client, agent_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/agents/{agent_def['id']}/approve",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        agent = await repo.get_agent(str(agent_def["id"]), str(org["id"]))
        assert agent["status"] == "active"

    async def test_reject_redirects(self, client, agent_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/reject",
            data=_csrf_data(client, {"reason": "test rejection"}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_reject_changes_status(self, client, agent_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/agents/{agent_def['id']}/reject",
            data=_csrf_data(client, {"reason": "test rejection"}),
        )
        repo = DefinitionRepository(db_pool)
        agent = await repo.get_agent(str(agent_def["id"]), str(org["id"]))
        assert agent["status"] == "rejected"


# ============================================================================
# Skill CRUD
# ============================================================================


class TestSkillCreate:
    async def test_create_redirects(self, client):
        resp = await client.post(
            "/definitions/skills/create",
            data=_csrf_data(
                client,
                {
                    "name": "Created Skill",
                    "description": "Created via test",
                    "content": "# Created Skill",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/definitions" in resp.headers["location"]

    async def test_create_no_csrf_fails(self, client):
        resp = await client.post(
            "/definitions/skills/create",
            data={"name": "No CSRF", "description": "x", "content": "x"},
        )
        assert resp.status_code in (403, 400)


class TestSkillUpdate:
    async def test_update_redirects(self, client, skill_def):
        resp = await client.post(
            f"/definitions/skills/{skill_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Updated Skill",
                    "description": "Updated",
                    "content": "# Updated",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_update_persists(self, client, skill_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/skills/{skill_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Renamed Skill",
                    "description": "New",
                    "content": "# New",
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        skill = await repo.get_skill(str(skill_def["id"]), str(org["id"]))
        assert skill["name"] == "Renamed Skill"


class TestSkillDelete:
    async def test_delete_redirects(self, client, skill_def):
        resp = await client.post(
            f"/definitions/skills/{skill_def['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_delete_removes(self, client, skill_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/skills/{skill_def['id']}/delete",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        skill = await repo.get_skill(str(skill_def["id"]), str(org["id"]))
        assert skill is None


class TestSkillApproveReject:
    async def test_approve_changes_status(self, client, skill_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/skills/{skill_def['id']}/approve",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        skill = await repo.get_skill(str(skill_def["id"]), str(org["id"]))
        assert skill["status"] == "active"

    async def test_reject_changes_status(self, client, skill_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/skills/{skill_def['id']}/reject",
            data=_csrf_data(client, {"reason": "test rejection"}),
        )
        repo = DefinitionRepository(db_pool)
        skill = await repo.get_skill(str(skill_def["id"]), str(org["id"]))
        assert skill["status"] == "rejected"


# ============================================================================
# Hook CRUD
# ============================================================================


class TestHookCreate:
    async def test_create_redirects(self, client):
        resp = await client.post(
            "/definitions/hooks/create",
            data=_csrf_data(
                client,
                {
                    "name": "Created Hook",
                    "description": "Created via test",
                    "trigger_event": "tool_call",
                    "action_type": "static_context",
                    "content": "Remember the test context.",
                    "config": '{"tool_names": ["read_file"]}',
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/definitions/hooks/" in resp.headers["location"]

    async def test_create_persists_config(self, client, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            "/definitions/hooks/create",
            data=_csrf_data(
                client,
                {
                    "name": "Persisted Hook",
                    "description": "Check persistence",
                    "trigger_event": "tool_call",
                    "action_type": "static_context",
                    "content": "Persisted context",
                    "config": '{"tool_names": ["edit_file"], "require_file_reference": true}',
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        result = await repo.list_hooks(str(org["id"]))
        hooks = result["items"]
        hook_summary = next(h for h in hooks if h["name"] == "Persisted Hook")
        hook = await repo.get_hook(str(hook_summary["id"]), str(org["id"]))
        assert hook["config"]["tool_names"] == ["edit_file"]

    async def test_create_no_csrf_fails(self, client):
        resp = await client.post(
            "/definitions/hooks/create",
            data={"name": "No CSRF", "action_type": "static_context"},
        )
        assert resp.status_code in (403, 400)


class TestHookUpdate:
    async def test_update_redirects(self, client, hook_def):
        resp = await client.post(
            f"/definitions/hooks/{hook_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Updated Hook",
                    "description": "Updated",
                    "trigger_event": "tool_call",
                    "action_type": "memory_lookup",
                    "content": "",
                    "config": '{"tool_names": ["read_file"], "max_memories": 2}',
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_update_persists(self, client, hook_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/hooks/{hook_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Renamed Hook",
                    "description": "New",
                    "trigger_event": "tool_call",
                    "action_type": "memory_lookup",
                    "content": "",
                    "config": '{"tool_names": ["grep_search"], "max_memories": 1}',
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        hook = await repo.get_hook(str(hook_def["id"]), str(org["id"]))
        assert hook["name"] == "Renamed Hook"
        assert hook["action_type"] == "memory_lookup"
        assert hook["config"]["tool_names"] == ["grep_search"]


class TestHookDelete:
    async def test_delete_redirects(self, client, hook_def):
        resp = await client.post(
            f"/definitions/hooks/{hook_def['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "tab=hooks" in resp.headers["location"]

    async def test_delete_removes(self, client, hook_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/hooks/{hook_def['id']}/delete",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        hook = await repo.get_hook(str(hook_def["id"]), str(org["id"]))
        assert hook is None


class TestHookApproveReject:
    async def test_approve_changes_status(self, client, hook_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/hooks/{hook_def['id']}/approve",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        hook = await repo.get_hook(str(hook_def["id"]), str(org["id"]))
        assert hook["status"] == "active"

    async def test_reject_changes_status(self, client, hook_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/hooks/{hook_def['id']}/reject",
            data=_csrf_data(client, {"reason": "test rejection"}),
        )
        repo = DefinitionRepository(db_pool)
        hook = await repo.get_hook(str(hook_def["id"]), str(org["id"]))
        assert hook["status"] == "rejected"


# ============================================================================
# MCP Server CRUD
# ============================================================================


class TestMcpCreate:
    async def test_create_redirects(self, client):
        resp = await client.post(
            "/definitions/mcp-servers/create",
            data=_csrf_data(
                client,
                {
                    "name": "Created MCP",
                    "description": "Created via test",
                    "server_type": "http",
                    "url": "http://localhost:8080",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/definitions" in resp.headers["location"]

    async def test_create_with_headers(self, client, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            "/definitions/mcp-servers/create",
            data=_csrf_data(
                client,
                {
                    "name": "MCP With Headers",
                    "description": "Has headers",
                    "server_type": "http",
                    "url": "http://localhost:8080",
                    "headers": '{"Authorization": "Bearer test"}',
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        result = await repo.list_mcp_servers(str(org["id"]))
        servers = result["items"] if isinstance(result, dict) else result
        found = [s for s in servers if s["name"] == "MCP With Headers"]
        assert len(found) == 1

    async def test_create_with_invalid_headers_json(self, client):
        """Invalid JSON in headers should not crash — falls back to empty dict."""
        resp = await client.post(
            "/definitions/mcp-servers/create",
            data=_csrf_data(
                client,
                {
                    "name": "Bad Headers MCP",
                    "description": "Invalid JSON",
                    "server_type": "http",
                    "url": "http://localhost:8080",
                    "headers": "not-json{{{",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_create_no_csrf_fails(self, client):
        resp = await client.post(
            "/definitions/mcp-servers/create",
            data={"name": "No CSRF", "description": "x", "server_type": "http"},
        )
        assert resp.status_code in (403, 400)


class TestMcpUpdate:
    async def test_update_redirects(self, client, mcp_def):
        resp = await client.post(
            f"/definitions/mcp-servers/{mcp_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Updated MCP",
                    "description": "Updated",
                    "server_type": "http",
                    "url": "http://localhost:9090",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_update_persists(self, client, mcp_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/mcp-servers/{mcp_def['id']}/update",
            data=_csrf_data(
                client,
                {
                    "name": "Renamed MCP",
                    "description": "New",
                    "server_type": "http",
                    "url": "http://localhost:7777",
                    "headers": '{"Authorization": "Bearer test"}',
                    "args": "--stdio\n--verbose",
                    "env_vars": "TOKEN=credential://github/access_token",
                },
            ),
        )
        repo = DefinitionRepository(db_pool)
        server = await repo.get_mcp_server(str(mcp_def["id"]), str(org["id"]))
        assert server["name"] == "Renamed MCP"
        assert server["server_type"] == "http"
        assert server["url"] == "http://localhost:7777"
        assert server["headers"] == {"Authorization": "Bearer test"}
        assert server["args"] == ["--stdio", "--verbose"]
        assert server["env_vars"] == {"TOKEN": "credential://github/access_token"}


class TestMcpDelete:
    async def test_delete_redirects(self, client, mcp_def):
        resp = await client.post(
            f"/definitions/mcp-servers/{mcp_def['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_delete_removes(self, client, mcp_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/mcp-servers/{mcp_def['id']}/delete",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        server = await repo.get_mcp_server(str(mcp_def["id"]), str(org["id"]))
        assert server is None


class TestMcpApproveReject:
    async def test_approve_changes_status(self, client, mcp_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/mcp-servers/{mcp_def['id']}/approve",
            data=_csrf_data(client),
        )
        repo = DefinitionRepository(db_pool)
        server = await repo.get_mcp_server(str(mcp_def["id"]), str(org["id"]))
        assert server["status"] == "active"

    async def test_reject_changes_status(self, client, mcp_def, db_pool, web_user):
        _user, org, _token = web_user
        await client.post(
            f"/definitions/mcp-servers/{mcp_def['id']}/reject",
            data=_csrf_data(client, {"reason": "test rejection"}),
        )
        repo = DefinitionRepository(db_pool)
        server = await repo.get_mcp_server(str(mcp_def["id"]), str(org["id"]))
        assert server["status"] == "rejected"


# ============================================================================
# Grant management (skill/MCP ↔ agent)
# ============================================================================


class TestGrantManagement:
    async def test_grant_skill_to_agent(self, client, agent_def, skill_def, db_pool, web_user):
        # Approve the skill first — get_agent_skills filters by status='active'
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        await repo.approve_skill(str(skill_def["id"]), str(org["id"]), str(_user["id"]))

        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-skill",
            data=_csrf_data(client, {"skill_id": str(skill_def["id"])}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        skills = await repo.get_agent_skills(str(agent_def["id"]))
        skill_ids = [str(s["id"]) for s in skills]
        assert str(skill_def["id"]) in skill_ids

    async def test_grant_skill_empty_id_skips(self, client, agent_def):
        """Empty skill_id should still redirect without error."""
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-skill",
            data=_csrf_data(client, {"skill_id": ""}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_revoke_skill_from_agent(self, client, agent_def, skill_def, db_pool):
        repo = DefinitionRepository(db_pool)
        await repo.grant_skill(str(agent_def["id"]), str(skill_def["id"]))
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/revoke-skill/{skill_def['id']}",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        skills = await repo.get_agent_skills(str(agent_def["id"]))
        skill_ids = [str(s["id"]) for s in skills]
        assert str(skill_def["id"]) not in skill_ids

    async def test_grant_mcp_to_agent(self, client, agent_def, mcp_def, db_pool, web_user):
        # Approve the MCP server first — get_agent_mcp_servers filters by status='active'
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        await repo.approve_mcp_server(str(mcp_def["id"]), str(org["id"]), str(_user["id"]))

        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-mcp",
            data=_csrf_data(client, {"mcp_server_id": str(mcp_def["id"])}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        servers = await repo.get_agent_mcp_servers(str(agent_def["id"]))
        server_ids = [str(s["id"]) for s in servers]
        assert str(mcp_def["id"]) in server_ids

    async def test_grant_mcp_empty_id_skips(self, client, agent_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-mcp",
            data=_csrf_data(client, {"mcp_server_id": ""}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_revoke_mcp_from_agent(self, client, agent_def, mcp_def, db_pool):
        repo = DefinitionRepository(db_pool)
        await repo.grant_mcp_server(str(agent_def["id"]), str(mcp_def["id"]))
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/revoke-mcp/{mcp_def['id']}",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        servers = await repo.get_agent_mcp_servers(str(agent_def["id"]))
        server_ids = [str(s["id"]) for s in servers]
        assert str(mcp_def["id"]) not in server_ids

    async def test_grant_hook_to_agent(self, client, agent_def, hook_def, db_pool, web_user):
        # Approve the hook to 'active' first — get_agent_hooks filters by
        # status='active'. Hook approval is two-step under the clearance
        # migration: proposed -> owner_approved (owner sign-off) -> active,
        # so it takes two approve_hook calls (same contract test_agent_hooks
        # pins).
        _user, org, _token = web_user
        repo = DefinitionRepository(db_pool)
        await repo.approve_hook(str(hook_def["id"]), str(org["id"]), str(_user["id"]))
        await repo.approve_hook(str(hook_def["id"]), str(org["id"]), str(_user["id"]))

        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-hook",
            data=_csrf_data(client, {"hook_id": str(hook_def["id"])}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        hooks = await repo.get_agent_hooks(str(agent_def["id"]))
        hook_ids = [str(h["id"]) for h in hooks]
        assert str(hook_def["id"]) in hook_ids

    async def test_grant_hook_empty_id_skips(self, client, agent_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-hook",
            data=_csrf_data(client, {"hook_id": ""}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_revoke_hook_from_agent(self, client, agent_def, hook_def, db_pool):
        repo = DefinitionRepository(db_pool)
        await repo.grant_hook(str(agent_def["id"]), str(hook_def["id"]))
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/revoke-hook/{hook_def['id']}",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        hooks = await repo.get_agent_hooks(str(agent_def["id"]))
        hook_ids = [str(h["id"]) for h in hooks]
        assert str(hook_def["id"]) not in hook_ids

    async def test_update_mcp_tools(self, client, agent_def, mcp_def, db_pool):
        repo = DefinitionRepository(db_pool)
        await repo.grant_mcp_server(str(agent_def["id"]), str(mcp_def["id"]))
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/mcp-tools/{mcp_def['id']}",
            data=_csrf_data(client, {"allowed_tools": "tool1, tool2, tool3"}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_update_mcp_tools_empty_clears(self, client, agent_def, mcp_def, db_pool):
        repo = DefinitionRepository(db_pool)
        await repo.grant_mcp_server(str(agent_def["id"]), str(mcp_def["id"]))
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/mcp-tools/{mcp_def['id']}",
            data=_csrf_data(client, {"allowed_tools": ""}),
            follow_redirects=False,
        )
        assert resp.status_code == 303

    async def test_grant_no_csrf_fails(self, client, agent_def, skill_def):
        resp = await client.post(
            f"/definitions/agents/{agent_def['id']}/grant-skill",
            data={"skill_id": str(skill_def["id"])},
        )
        assert resp.status_code in (403, 400)


# ============================================================================
# Member-role users get 403 on all mutating endpoints
# ============================================================================


@pytest_asyncio.fixture
async def member_user(db_pool, web_prefix):
    """Create a member-role user in the same org as web_user."""
    org_repo = OrganizationRepository(db_pool)
    org = await org_repo.create(name=f"{web_prefix}member_org")
    user_repo = UserRepository(db_pool)
    user = await user_repo.create(
        external_id=f"{web_prefix}member",
        provider="local",
        organization_id=org["id"],
        email=f"{web_prefix}member@test.com",
        display_name=f"{web_prefix}Member",
        role="member",
    )
    token = await create_session(db_pool, user["id"])
    return user, org, token


@pytest_asyncio.fixture
async def member_client(db_pool, member_user):
    """httpx client authenticated as a member-role user."""
    _user, _org, session_token = member_user
    csrf_token = "test-csrf-token-member456"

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
async def member_agent_def(db_pool, member_user):
    """Agent definition in the member user's org."""
    _user, org, _token = member_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_agent(
        name="Member Test Agent",
        description="Agent for member tests",
        content="# Member Test Agent",
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def member_skill_def(db_pool, member_user):
    """Skill definition in the member user's org."""
    _user, org, _token = member_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_skill(
        name="Member Test Skill",
        description="Skill for member tests",
        content="# Member Test Skill",
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def member_mcp_def(db_pool, member_user):
    """MCP server definition in the member user's org."""
    _user, org, _token = member_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_mcp_server(
        name="Member Test MCP",
        description="MCP for member tests",
        server_type="http",
        url="http://localhost:9999",
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


@pytest_asyncio.fixture
async def member_hook_def(db_pool, member_user):
    """Hook definition in the member user's org."""
    _user, org, _token = member_user
    repo = DefinitionRepository(db_pool)
    return await repo.create_hook(
        name="Member Test Hook",
        description="Hook for member tests",
        trigger_event="tool_call",
        action_type="static_context",
        content="Member context",
        config={"tool_names": ["read_file"]},
        org_id=str(org["id"]),
        created_by=str(_user["id"]),
    )


class TestMemberRoleBlocked:
    """Member-role users must get 403 on all mutating definition endpoints."""

    # --- Agent CRUD ---

    async def test_member_cannot_create_agent(self, member_client):
        resp = await member_client.post(
            "/definitions/agents/create",
            data=_csrf_data(member_client, {"name": "X", "description": "X", "content": "X"}),
        )
        assert resp.status_code == 403

    async def test_member_cannot_update_agent(self, member_client, member_agent_def):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/update",
            data=_csrf_data(
                member_client, {"name": "X", "description": "X", "content": "X"}
            ),
        )
        assert resp.status_code == 403

    async def test_member_cannot_delete_agent(self, member_client, member_agent_def):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/delete",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 403

    async def test_member_can_approve_owned_agent(self, member_client, member_agent_def):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/approve",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 303

    async def test_member_can_reject_owned_agent(self, member_client, member_agent_def):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/reject",
            data=_csrf_data(member_client, {"reason": "test rejection"}),
        )
        assert resp.status_code == 303

    # --- Skill CRUD ---

    async def test_member_cannot_create_skill(self, member_client):
        resp = await member_client.post(
            "/definitions/skills/create",
            data=_csrf_data(member_client, {"name": "X", "description": "X", "content": "X"}),
        )
        assert resp.status_code == 403

    async def test_member_cannot_update_skill(self, member_client, member_skill_def):
        resp = await member_client.post(
            f"/definitions/skills/{member_skill_def['id']}/update",
            data=_csrf_data(
                member_client, {"name": "X", "description": "X", "content": "X"}
            ),
        )
        assert resp.status_code == 403

    async def test_member_cannot_delete_skill(self, member_client, member_skill_def):
        resp = await member_client.post(
            f"/definitions/skills/{member_skill_def['id']}/delete",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 403

    async def test_member_can_approve_owned_skill(self, member_client, member_skill_def):
        resp = await member_client.post(
            f"/definitions/skills/{member_skill_def['id']}/approve",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 303

    async def test_member_can_reject_owned_skill(self, member_client, member_skill_def):
        resp = await member_client.post(
            f"/definitions/skills/{member_skill_def['id']}/reject",
            data=_csrf_data(member_client, {"reason": "test rejection"}),
        )
        assert resp.status_code == 303

    # --- Hook CRUD ---

    async def test_member_cannot_create_hook(self, member_client):
        resp = await member_client.post(
            "/definitions/hooks/create",
            data=_csrf_data(
                member_client,
                {"name": "X", "description": "X", "action_type": "static_context"},
            ),
        )
        assert resp.status_code == 403

    async def test_member_cannot_update_hook(self, member_client, member_hook_def):
        resp = await member_client.post(
            f"/definitions/hooks/{member_hook_def['id']}/update",
            data=_csrf_data(
                member_client,
                {
                    "name": "X",
                    "description": "X",
                    "trigger_event": "tool_call",
                    "action_type": "static_context",
                    "config": "{}",
                },
            ),
        )
        assert resp.status_code == 403

    async def test_member_cannot_delete_hook(self, member_client, member_hook_def):
        resp = await member_client.post(
            f"/definitions/hooks/{member_hook_def['id']}/delete",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 403

    async def test_member_can_stage_owned_hook_approval(self, member_client, member_hook_def):
        resp = await member_client.post(
            f"/definitions/hooks/{member_hook_def['id']}/approve",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 303

    async def test_member_rejects_own_proposal_but_not_others(
        self, member_client, member_hook_def, db_pool, member_user, web_user
    ):
        # Approve/reject are the owner sign-off surface: a member who OWNS a
        # proposed hook signs off on it himself (proposed -> owner_approved is
        # "owner approved", rejected == owner withdrawing the proposal), per
        # `_require_definition_approval_access` (admin/owner role OR resource
        # owner via can_modify). Members without ownership stay blocked.
        resp = await member_client.post(
            f"/definitions/hooks/{member_hook_def['id']}/reject",
            data=_csrf_data(member_client, {"reason": "test rejection"}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        repo = DefinitionRepository(db_pool)
        rejected = await repo.get_hook(
            str(member_hook_def["id"]), str(member_user[1]["id"])
        )
        assert rejected["status"] == "rejected"

        # A hook the member does not own (org-shared, owner-less) cannot be
        # rejected by a plain member.
        shared = await repo.create_hook(
            name="Member Org Shared Hook",
            description="Org-shared hook",
            trigger_event="tool_call",
            action_type="static_context",
            content="Shared context",
            config={"tool_names": ["read_file"]},
            org_id=str(member_user[1]["id"]),
            created_by=str(member_user[0]["id"]),
            shared_with_org=True,
        )
        resp2 = await member_client.post(
            f"/definitions/hooks/{shared['id']}/reject",
            data=_csrf_data(member_client, {"reason": "test rejection"}),
            follow_redirects=False,
        )
        assert resp2.status_code in (403, 404)

    # --- MCP Server CRUD ---

    async def test_member_cannot_create_mcp(self, member_client):
        resp = await member_client.post(
            "/definitions/mcp-servers/create",
            data=_csrf_data(
                member_client,
                {"name": "X", "description": "X", "command": "echo", "args": "hi"},
            ),
        )
        assert resp.status_code == 403

    async def test_member_cannot_update_mcp(self, member_client, member_mcp_def):
        resp = await member_client.post(
            f"/definitions/mcp-servers/{member_mcp_def['id']}/update",
            data=_csrf_data(
                member_client,
                {"name": "X", "description": "X", "command": "echo", "args": "hi"},
            ),
        )
        assert resp.status_code == 403

    async def test_member_cannot_delete_mcp(self, member_client, member_mcp_def):
        resp = await member_client.post(
            f"/definitions/mcp-servers/{member_mcp_def['id']}/delete",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 403

    async def test_member_cannot_approve_mcp(self, member_client, member_mcp_def):
        resp = await member_client.post(
            f"/definitions/mcp-servers/{member_mcp_def['id']}/approve",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 403

    async def test_member_cannot_reject_mcp(self, member_client, member_mcp_def):
        resp = await member_client.post(
            f"/definitions/mcp-servers/{member_mcp_def['id']}/reject",
            data=_csrf_data(member_client, {"reason": "test rejection"}),
        )
        assert resp.status_code == 403

    # --- Capability attach/detach ---
    #
    # Attaching no longer requires a role: it requires read clearance on both
    # the agent and the capability, enforced inside the repository. A member who
    # can see both ends may attach. That is safe because an attachment takes
    # effect for nobody else until they approve it themselves.

    async def test_member_can_grant_skill(
        self, member_client, member_agent_def, member_skill_def, db_pool
    ):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/grant-skill",
            data=_csrf_data(member_client, {"skill_id": str(member_skill_def["id"])}),
        )
        assert resp.status_code == 303

        # Assert on the junction row: the fixture skill is still 'proposed', so
        # the active-only capability loader would not surface it yet.
        async with db_pool.acquire() as conn:
            attached = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM agent_skills "
                "WHERE agent_id = $1 AND skill_id = $2)",
                member_agent_def["id"],
                member_skill_def["id"],
            )
        assert attached is True

    async def test_member_can_revoke_skill(
        self, member_client, member_agent_def, member_skill_def, db_pool
    ):
        org_id = str(member_agent_def["organization_id"])
        repo = DefinitionRepository(db_pool)
        await repo.grant_capability(
            agent_id=str(member_agent_def["id"]),
            capability_type="skill",
            capability_id=str(member_skill_def["id"]),
            org_id=org_id,
            actor_user_id=str(member_agent_def["created_by"]),
        )

        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/revoke-skill/{member_skill_def['id']}",
            data=_csrf_data(member_client),
        )
        assert resp.status_code == 303
        remaining = await repo.get_agent_skills(
            str(member_agent_def["id"]), org_id
        )
        assert str(member_skill_def["id"]) not in {str(s["id"]) for s in remaining}

    async def test_member_can_grant_mcp(
        self, member_client, member_agent_def, member_mcp_def
    ):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/grant-mcp",
            data=_csrf_data(member_client, {"server_id": str(member_mcp_def["id"])}),
        )
        assert resp.status_code == 303

    async def test_member_can_grant_hook(
        self, member_client, member_agent_def, member_hook_def
    ):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/grant-hook",
            data=_csrf_data(member_client, {"hook_id": str(member_hook_def["id"])}),
        )
        assert resp.status_code == 303

    async def test_member_cannot_attach_to_an_agent_they_cannot_see(
        self, member_client, member_user, member_skill_def, db_pool
    ):
        """Attaching is gated by read clearance on the *agent*, not by role."""
        _user, org, _token = member_user
        repo = DefinitionRepository(db_pool)
        hidden_agent = await repo.create_agent(
            name="Hidden Agent",
            description="Owned by someone else",
            content="# Hidden Agent",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            owner_user_id=str(_user["id"]),
            status="active",
        )
        # Strip the creator's own clearance so the member truly cannot see it.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM auth_clearances WHERE auth_id = "
                "(SELECT auth_id FROM agent_definitions WHERE id = $1)",
                hidden_agent["id"],
            )

        resp = await member_client.post(
            f"/definitions/agents/{hidden_agent['id']}/grant-skill",
            data=_csrf_data(member_client, {"skill_id": str(member_skill_def["id"])}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "error=" in resp.headers["location"]

    async def test_member_cannot_attach_a_skill_they_cannot_see(
        self, member_client, member_user, member_agent_def, db_pool
    ):
        _user, org, _token = member_user
        repo = DefinitionRepository(db_pool)
        hidden_skill = await repo.create_skill(
            name="Hidden Skill",
            description="Owned by someone else",
            content="# Hidden Skill",
            org_id=str(org["id"]),
            created_by=str(_user["id"]),
            owner_user_id=str(_user["id"]),
            status="active",
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM auth_clearances WHERE auth_id = "
                "(SELECT auth_id FROM skill_definitions WHERE id = $1)",
                hidden_skill["id"],
            )

        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/grant-skill",
            data=_csrf_data(member_client, {"skill_id": str(hidden_skill["id"])}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "error=" in resp.headers["location"]

    async def test_second_attach_returns_already_attached_warning(
        self, member_client, member_agent_def, member_skill_def, db_pool
    ):
        """One row per (agent, capability); a second attacher is told to approve."""
        org_id = str(member_agent_def["organization_id"])
        repo = DefinitionRepository(db_pool)
        await repo.grant_capability(
            agent_id=str(member_agent_def["id"]),
            capability_type="skill",
            capability_id=str(member_skill_def["id"]),
            org_id=org_id,
            actor_user_id=str(member_agent_def["created_by"]),
        )
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/grant-skill",
            data=_csrf_data(member_client, {"skill_id": str(member_skill_def["id"])}),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "warning=" in resp.headers["location"]

    async def test_member_cannot_update_mcp_tools(
        self, member_client, member_agent_def, member_mcp_def
    ):
        resp = await member_client.post(
            f"/definitions/agents/{member_agent_def['id']}/mcp-tools/{member_mcp_def['id']}",
            data=_csrf_data(member_client, {"allowed_tools": "tool1"}),
        )
        assert resp.status_code == 403

    # --- Read-only endpoints remain accessible to members ---

    async def test_member_can_list_definitions(self, member_client):
        resp = await member_client.get("/definitions")
        assert resp.status_code == 200

    async def test_member_can_view_agent_detail(self, member_client, member_agent_def):
        resp = await member_client.get(f"/definitions/agents/{member_agent_def['id']}")
        assert resp.status_code == 200

    async def test_member_can_view_skill_detail(self, member_client, member_skill_def):
        resp = await member_client.get(f"/definitions/skills/{member_skill_def['id']}")
        assert resp.status_code == 200

    async def test_member_can_view_mcp_detail(self, member_client, member_mcp_def):
        resp = await member_client.get(f"/definitions/mcp-servers/{member_mcp_def['id']}")
        assert resp.status_code == 200

    async def test_member_can_view_hook_detail(self, member_client, member_hook_def):
        resp = await member_client.get(f"/definitions/hooks/{member_hook_def['id']}")
        assert resp.status_code == 200
