"""Integration tests for memory web routes in web/routes.py.

Tests the HTML-serving memory endpoints:
- GET  /memories                              (list/search memories)
- GET  /memories/new                          (new memory form)
- POST /memories/new                          (create memory)
- GET  /memories/{memory_id}                  (view memory detail)
- GET  /memories/{memory_id}/edit             (edit form)
- POST /memories/{memory_id}/edit             (submit edit)
- POST /memories/{memory_id}/share            (toggle sharing)
- POST /memories/{memory_id}/delete           (delete memory)
- POST /memories/{memory_id}/restore/{version} (restore version)

Uses real DB sessions + CSRF tokens through the full ASGI stack.
"""

import json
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
    set_user_password,
)
from lucent.db import MemoryRepository, OrganizationRepository, UserRepository
from lucent.models.memory import MAX_MEMORY_CONTENT_CHARS

TEST_PASSWORD = "TestPass1"


# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def web_prefix(db_pool):
    """Unique prefix and cleanup for web memory tests."""
    test_id = str(uuid4())[:8]
    prefix = f"test_webmem_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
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
    """Create user + org with a password set for web memory tests."""
    org_repo = OrganizationRepository(db_pool)
    org = await org_repo.create(name=f"{web_prefix}org")
    user_repo = UserRepository(db_pool)
    user = await user_repo.create(
        external_id=f"{web_prefix}user",
        provider="basic",
        organization_id=org["id"],
        email=f"{web_prefix}user@test.com",
        display_name=f"{web_prefix}User",
    )
    await set_user_password(db_pool, user["id"], TEST_PASSWORD)
    token = await create_session(db_pool, user["id"])
    return user, org, token


@pytest_asyncio.fixture
async def client(db_pool, web_user):
    """httpx client with session + CSRF cookies pre-set."""
    _user, _org, session_token = web_user
    csrf_token = "test-csrf-token-mem123"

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
async def admin_client(db_pool, web_user, web_prefix):
    """httpx client authenticated as an admin in the test organization."""
    _user, org, _token = web_user
    admin = await UserRepository(db_pool).create(
        external_id=f"{web_prefix}admin",
        provider="basic",
        organization_id=org["id"],
        email=f"{web_prefix}admin@test.com",
        display_name=f"{web_prefix}Admin",
        role="admin",
    )
    await set_user_password(db_pool, admin["id"], TEST_PASSWORD)
    session_token = await create_session(db_pool, admin["id"])
    csrf_token = "test-csrf-token-admin123"

    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={
            SESSION_COOKIE_NAME: session_token,
            CSRF_COOKIE_NAME: csrf_token,
        },
    ) as admin_http_client:
        admin_http_client._csrf_token = csrf_token  # type: ignore[attr-defined]
        yield admin_http_client


@pytest_asyncio.fixture
async def scoped_daemon_memory(db_pool, web_user, web_prefix):
    """Create daemon-authored output stored in the target human's scope."""
    user, org, _token = web_user
    memory = await MemoryRepository(db_pool).create(
        username="Lucent Daemon",
        type="experience",
        content=f"{web_prefix}Daemon memory before admin edit",
        tags=["daemon", "review-outcome"],
        user_id=user["id"],
        organization_id=org["id"],
        shared=True,
    )
    yield memory
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM memory_audit_log WHERE memory_id = $1", memory["id"])
        await conn.execute("DELETE FROM memory_access_log WHERE memory_id = $1", memory["id"])
        await conn.execute("DELETE FROM memories WHERE id = $1", memory["id"])


@pytest_asyncio.fixture
async def web_memory(db_pool, web_user, web_prefix):
    """Create a memory owned by the test user."""
    user, org, _token = web_user
    repo = MemoryRepository(db_pool)
    memory = await repo.create(
        username=f"{web_prefix}User",
        type="experience",
        content="Test memory content for web tests",
        tags=["test", "web"],
        importance=5,
        user_id=user["id"],
        organization_id=org["id"],
    )
    return memory


@pytest_asyncio.fixture
async def other_user_memory(db_pool, web_user, web_prefix):
    """Create a second user in the same org with a memory owned by them."""
    _user, org, _token = web_user
    user_repo = UserRepository(db_pool)
    other_user = await user_repo.create(
        external_id=f"{web_prefix}other",
        provider="basic",
        organization_id=org["id"],
        email=f"{web_prefix}other@test.com",
        display_name=f"{web_prefix}Other",
    )
    repo = MemoryRepository(db_pool)
    memory = await repo.create(
        username=f"{web_prefix}Other",
        type="experience",
        content="Other user memory content",
        tags=["test", "other"],
        importance=5,
        user_id=other_user["id"],
        organization_id=org["id"],
        shared=True,
    )
    return memory


def _csrf_data(client: httpx.AsyncClient, extra: dict | None = None) -> dict:
    """Build form data dict with CSRF token included."""
    data = {CSRF_FIELD_NAME: client._csrf_token}  # type: ignore[attr-defined]
    if extra:
        data.update(extra)
    return data


# ============================================================================
# GET /memories — list / search
# ============================================================================


class TestMemoriesList:
    async def test_list_returns_html(self, client, web_memory):
        resp = await client.get("/memories")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_list_contains_memories_text(self, client, web_memory):
        resp = await client.get("/memories")
        assert "memor" in resp.text.lower()

    async def test_list_shows_access_count(self, client, web_memory, db_pool, web_user):
        user, org, _token = web_user
        from lucent.db.access import AccessRepository

        access_repo = AccessRepository(db_pool)
        await access_repo.log_access(
            memory_id=web_memory["id"],
            access_type="view",
            user_id=user["id"],
            organization_id=org["id"],
        )

        resp = await client.get("/memories")
        assert resp.status_code == 200
        assert "views" in resp.text

    async def test_list_with_query_param(self, client, web_memory):
        resp = await client.get("/memories", params={"q": "Test memory"})
        assert resp.status_code == 200

    async def test_list_with_type_filter(self, client, web_memory):
        resp = await client.get("/memories", params={"type": "experience"})
        assert resp.status_code == 200

    async def test_list_with_tag_filter(self, client, web_memory):
        resp = await client.get("/memories", params={"tag": "test"})
        assert resp.status_code == 200

    async def test_list_pagination(self, client, web_memory):
        resp = await client.get("/memories", params={"page": "2"})
        assert resp.status_code == 200

    async def test_list_unauthenticated_redirects(self, db_pool):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/memories", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")

    async def test_list_repo_acl_filters_repo_tagged_memories(
        self, client, db_pool, web_user, web_prefix, monkeypatch
    ):
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Hidden repo list memory",
            tags=["acl-list"],
            metadata={"repo": "org/private-repo"},
            user_id=user["id"],
            organization_id=org["id"],
        )
        await repo.create(
            username=f"{web_prefix}User",
            type="experience",
            content=f"{web_prefix}Visible list memory",
            tags=["acl-list"],
            user_id=user["id"],
            organization_id=org["id"],
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        resp = await client.get("/memories", params={"tag": "acl-list"})
        assert resp.status_code == 200
        assert f"{web_prefix}Visible list memory" in resp.text
        assert f"{web_prefix}Hidden repo list memory" not in resp.text


# ============================================================================
# GET /knowledge — knowledge tree
# ============================================================================


class TestKnowledgeTree:
    async def test_repo_root_memory_is_available_from_repo_node(
        self, client, db_pool, web_user, web_prefix, monkeypatch
    ):
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        root_memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=(
                f"{web_prefix}Project environment assessment\n\n"
                "## Source Layout\nsrc/lucent contains the app.\n"
                "## Build/test\nRun pytest and ruff before shipping."
            ),
            tags=["knowledge-tree", "repo-root", "environment", "codebase"],
            importance=8,
            metadata={"repo": "org/root-visible", "category": "architecture"},
            user_id=user["id"],
            organization_id=org["id"],
            shared=True,
        )
        audit_memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}One-off audit result, needs review",
            tags=["knowledge-tree", "needs-review", "research"],
            importance=9,
            metadata={"repo": "org/root-visible", "category": "research"},
            user_id=user["id"],
            organization_id=org["id"],
            shared=True,
        )
        await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}File-level child memory",
            tags=["knowledge-tree", "file"],
            importance=5,
            metadata={
                "repo": "org/root-visible",
                "directory": "src/",
                "filename": "src/app.py",
            },
            user_id=user["id"],
            organization_id=org["id"],
            shared=True,
        )
        superseded_memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Superseded redirect memory",
            tags=["knowledge-tree", "superseded", "do_not_consolidate"],
            importance=10,
            metadata={"repo": "org/root-visible", "category": "redirect"},
            user_id=user["id"],
            organization_id=org["id"],
            shared=True,
        )
        consolidating_memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Consolidating file memory",
            tags=["knowledge-tree", "file"],
            importance=5,
            metadata={
                "repo": "org/root-visible",
                "directory": "src/",
                "filename": "src/consolidating.py",
            },
            user_id=user["id"],
            organization_id=org["id"],
            shared=True,
        )
        archived_memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Archived file memory",
            tags=["knowledge-tree", "file"],
            importance=5,
            metadata={
                "repo": "org/root-visible",
                "directory": "src/",
                "filename": "src/archived.py",
            },
            user_id=user["id"],
            organization_id=org["id"],
            shared=True,
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE memories SET lifecycle_stage = 'consolidating' WHERE id = $1",
                consolidating_memory["id"],
            )
            await conn.execute(
                "UPDATE memories SET lifecycle_stage = 'archived' WHERE id = $1",
                archived_memory["id"],
            )

        async def _repo_exists(self, repo_full_name):  # pragma: no cover - signature shim
            return True

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_repo_exists",
            _repo_exists,
        )

        resp = await client.get("/knowledge")

        assert resp.status_code == 200
        assert "org/root-visible" in resp.text
        assert str(root_memory["id"]) in resp.text
        assert str(audit_memory["id"]) not in resp.text
        assert str(superseded_memory["id"]) not in resp.text
        assert str(consolidating_memory["id"]) in resp.text
        assert str(archived_memory["id"]) not in resp.text
        match = re.search(r"const treeData = (.*?);\n", resp.text, re.S)
        assert match is not None
        tree = json.loads(match.group(1))
        assert tree["org/root-visible"]["memory"]["id"] == str(root_memory["id"])
        # Parent nodes keep immediate row-click expand/collapse, while the
        # explicit info badge exposes the root memory details.
        assert "showNodeDetail(n);" in resp.text
        assert "memory-open" in resp.text
        assert "if (n.childIdxs.length > 0)" in resp.text
        assert "toggleNode(idx);" in resp.text


# ============================================================================
# GET /memories/new — new memory form
# ============================================================================


class TestMemoryNewForm:
    async def test_new_form_returns_html(self, client):
        resp = await client.get("/memories/new")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_new_form_unauthenticated_redirects(self, db_pool):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/memories/new", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")


# ============================================================================
# POST /memories/new — create memory
# ============================================================================


class TestMemoryNewSubmit:
    async def test_create_redirects_to_detail(self, client):
        resp = await client.post(
            "/memories/new",
            data=_csrf_data(
                client,
                {
                    "type": "experience",
                    "content": "Created via test",
                    "tags": "test,create",
                    "importance": "5",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "/memories/" in resp.headers["location"]

    async def test_create_individual_returns_400(self, client):
        resp = await client.post(
            "/memories/new",
            data=_csrf_data(
                client,
                {
                    "type": "individual",
                    "content": "Should not work",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 400

    async def test_create_retired_type_returns_400(self, client):
        resp = await client.post(
            "/memories/new",
            data=_csrf_data(
                client,
                {
                    "type": "procedural",
                    "content": "Should not work",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "invalid memory type" in resp.text.lower()

    async def test_create_missing_csrf_fails(self, client):
        resp = await client.post(
            "/memories/new",
            data={
                "type": "experience",
                "content": "No CSRF",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_create_unauthenticated_redirects(self, db_pool):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        csrf = "test-csrf-unauth"
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={CSRF_COOKIE_NAME: csrf},
        ) as c:
            resp = await c.post(
                "/memories/new",
                data={CSRF_FIELD_NAME: csrf, "type": "experience", "content": "x"},
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")


# ============================================================================
# GET /memories/{id} — memory detail
# ============================================================================


class TestMemoryDetail:
    async def test_detail_returns_html(self, client, web_memory):
        resp = await client.get(f"/memories/{web_memory['id']}")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_detail_contains_content(self, client, web_memory):
        resp = await client.get(f"/memories/{web_memory['id']}")
        assert "Test memory content" in resp.text

    async def test_detail_shows_access_count(self, client, web_memory):
        resp = await client.get(f"/memories/{web_memory['id']}")
        assert resp.status_code == 200
        assert "Access Count" in resp.text

    async def test_detail_has_clear_owner_actions_with_csrf(self, client, web_memory):
        resp = await client.get(f"/memories/{web_memory['id']}")
        assert resp.status_code == 200
        assert f'href="/memories/{web_memory["id"]}/edit"' in resp.text
        assert f'action="/memories/{web_memory["id"]}/delete"' in resp.text
        assert CSRF_FIELD_NAME in resp.text
        assert client._csrf_token in resp.text  # type: ignore[attr-defined]

    async def test_admin_sees_edit_for_daemon_memory_without_owner_actions(
        self, admin_client, scoped_daemon_memory
    ):
        resp = await admin_client.get(f"/memories/{scoped_daemon_memory['id']}")
        assert resp.status_code == 200
        assert f'href="/memories/{scoped_daemon_memory["id"]}/edit"' in resp.text
        # An admin may delete a daemon-authored memory (they hold
        # MEMORY_DELETE_ANY); what matters is that the owner-only share
        # control is absent, because the admin does not own the row.
        assert f'action="/memories/{scoped_daemon_memory["id"]}/share"' not in resp.text

    async def test_detail_does_not_show_legacy_feedback_for_daemon_tag(
        self, client, db_pool, web_user, web_prefix
    ):
        user, org, _token = web_user
        memory = await MemoryRepository(db_pool).create(
            username=f"{web_prefix}User",
            type="experience",
            content="Daemon-tagged memory should not show accept/reject controls",
            tags=["daemon", "needs-review"],
            importance=5,
            user_id=user["id"],
            organization_id=org["id"],
        )

        resp = await client.get(f"/memories/{memory['id']}")
        assert resp.status_code == 200
        assert "Feedback" not in resp.text
        assert "Accept" not in resp.text
        assert "Reject" not in resp.text

    async def test_detail_shows_version_content_changes(self, client, web_memory):
        await client.post(
            f"/memories/{web_memory['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "content": "Updated version history content",
                    "tags": "updated,history",
                    "importance": "7",
                },
            ),
        )

        resp = await client.get(f"/memories/{web_memory['id']}")
        assert resp.status_code == 200
        assert "Content changed — view before/after" in resp.text
        assert "Before edit" in resp.text
        assert "After edit" in resp.text
        assert "Test memory content for web tests" in resp.text
        assert "Updated version history content" in resp.text
        assert "View tag, importance, and metadata changes" in resp.text

    async def test_detail_not_found(self, client):
        resp = await client.get(f"/memories/{uuid4()}")
        assert resp.status_code == 404

    async def test_detail_unauthenticated_redirects(self, db_pool, web_memory):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get(f"/memories/{web_memory['id']}", follow_redirects=False)
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")

    async def test_detail_repo_tagged_memory_denied_when_acl_fails(
        self, client, db_pool, web_user, web_prefix, monkeypatch
    ):
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Hidden repo detail memory",
            tags=["acl-detail"],
            metadata={"repo": "org/private-repo"},
            user_id=user["id"],
            organization_id=org["id"],
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        resp = await client.get(f"/memories/{memory['id']}")
        assert resp.status_code == 404


# ============================================================================
# GET /memories/{id}/edit — edit form
# ============================================================================


class TestMemoryEditForm:
    async def test_edit_form_returns_html(self, client, web_memory):
        resp = await client.get(f"/memories/{web_memory['id']}/edit")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_edit_form_not_found(self, client):
        resp = await client.get(f"/memories/{uuid4()}/edit")
        assert resp.status_code == 404

    async def test_edit_form_other_user_returns_403(self, client, other_user_memory):
        resp = await client.get(f"/memories/{other_user_memory['id']}/edit")
        assert resp.status_code == 403

    async def test_edit_form_unauthenticated_redirects(self, db_pool, web_memory):
        app = create_app()
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get(
                f"/memories/{web_memory['id']}/edit",
                follow_redirects=False,
            )
            assert resp.status_code == 303
            assert "/login" in resp.headers.get("location", "")

    async def test_edit_form_repo_tagged_memory_denied_when_acl_fails(
        self, client, db_pool, web_user, web_prefix, monkeypatch
    ):
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Hidden repo edit memory",
            tags=["acl-edit"],
            metadata={"repo": "org/private-repo"},
            user_id=user["id"],
            organization_id=org["id"],
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        resp = await client.get(f"/memories/{memory['id']}/edit")
        assert resp.status_code == 404


# ============================================================================
# POST /memories/{id}/edit — submit edit
# ============================================================================


class TestMemoryEditSubmit:
    async def test_edit_redirects_to_detail(self, client, web_memory):
        resp = await client.post(
            f"/memories/{web_memory['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "content": "Updated content",
                    "tags": "updated",
                    "importance": "7",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert f"/memories/{web_memory['id']}" in resp.headers["location"]

    async def test_edit_persists_changes(self, client, web_memory, db_pool, web_user):
        user, org, _token = web_user
        await client.post(
            f"/memories/{web_memory['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "content": "Persisted update",
                    "tags": "persisted",
                    "importance": "8",
                },
            ),
        )
        repo = MemoryRepository(db_pool)
        updated = await repo.get_accessible(
            web_memory["id"],
            user["id"],
            org["id"],
        )
        assert updated["content"] == "Persisted update"

    async def test_edit_not_found(self, client):
        resp = await client.post(
            f"/memories/{uuid4()}/edit",
            data=_csrf_data(
                client,
                {
                    "content": "x",
                    "tags": "",
                    "importance": "5",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_edit_other_user_returns_403(self, client, other_user_memory):
        resp = await client.post(
            f"/memories/{other_user_memory['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "content": "Hacked",
                    "tags": "",
                    "importance": "5",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_admin_can_edit_daemon_memory(
        self, admin_client, scoped_daemon_memory, db_pool
    ):
        resp = await admin_client.post(
            f"/memories/{scoped_daemon_memory['id']}/edit",
            data=_csrf_data(
                admin_client,
                {
                    "content": "Daemon memory updated by admin",
                    "tags": "daemon,review-outcome",
                    "importance": "8",
                },
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        async with db_pool.acquire() as conn:
            content = await conn.fetchval(
                "SELECT content FROM memories WHERE id = $1",
                scoped_daemon_memory["id"],
            )
        assert content == "Daemon memory updated by admin"

    async def test_admin_cannot_edit_ordinary_member_memory(
        self, admin_client, other_user_memory
    ):
        resp = await admin_client.post(
            f"/memories/{other_user_memory['id']}/edit",
            data=_csrf_data(
                admin_client,
                {"content": "Disallowed", "tags": "", "importance": "5"},
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_edit_missing_csrf_fails(self, client, web_memory):
        resp = await client.post(
            f"/memories/{web_memory['id']}/edit",
            data={
                "content": "No CSRF",
                "tags": "",
                "importance": "5",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 403


# ============================================================================
# POST /memories/{id}/share — toggle sharing
# ============================================================================


class TestMemoryShare:
    async def test_share_is_not_gated_by_deployment_mode(self, client, web_memory):
        """Sharing is a permission, not a mode.

        This used to return 404 unless ``LUCENT_MODE=team``; capability is now
        decided by ``Permission.MEMORY_SHARE`` and the access-control layer, so
        a signed-in owner may share in any mode.
        """
        resp = await client.post(
            f"/memories/{web_memory['id']}/share",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code in (200, 303), (
            "share must not be refused merely because the instance reports "
            f"itself as personal; got {resp.status_code}"
        )


# ============================================================================
# POST /memories/{id}/delete — delete memory
# ============================================================================


class TestMemoryDelete:
    async def test_delete_redirects_to_list(self, client, web_memory):
        resp = await client.post(
            f"/memories/{web_memory['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/memories"

    async def test_delete_removes_memory(self, client, web_memory, db_pool, web_user):
        user, org, _token = web_user
        await client.post(
            f"/memories/{web_memory['id']}/delete",
            data=_csrf_data(client),
        )
        repo = MemoryRepository(db_pool)
        result = await repo.get_accessible(web_memory["id"], user["id"], org["id"])
        assert result is None

    async def test_delete_not_found(self, client):
        resp = await client.post(
            f"/memories/{uuid4()}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_delete_other_user_returns_403(self, client, other_user_memory):
        resp = await client.post(
            f"/memories/{other_user_memory['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_delete_individual_type_returns_400(
        self,
        client,
        db_pool,
        web_user,
        web_prefix,
    ):
        """Individual memories cannot be deleted via web."""
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        individual = await repo.create(
            username=f"{web_prefix}User",
            type="individual",
            content="Individual memory",
            tags=["individual"],
            importance=5,
            user_id=user["id"],
            organization_id=org["id"],
        )
        resp = await client.post(
            f"/memories/{individual['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 400

    async def test_delete_missing_csrf_fails(self, client, web_memory):
        resp = await client.post(
            f"/memories/{web_memory['id']}/delete",
            data={},
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_delete_repo_tagged_memory_denied_when_acl_fails(
        self, client, db_pool, web_user, web_prefix, monkeypatch
    ):
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{web_prefix}User",
            type="technical",
            content=f"{web_prefix}Hidden repo delete memory",
            tags=["acl-delete"],
            metadata={"repo": "org/private-repo"},
            user_id=user["id"],
            organization_id=org["id"],
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        resp = await client.post(
            f"/memories/{memory['id']}/delete",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 404


# ============================================================================
# POST /memories/{id}/restore/{version} — restore version
# ============================================================================


class TestMemoryRestore:
    async def test_restore_redirects_to_detail(
        self,
        client,
        db_pool,
        web_user,
        web_prefix,
    ):
        """Create a memory, edit it (creating version 2), then restore to version 1."""
        user, org, _token = web_user
        repo = MemoryRepository(db_pool)
        from lucent.db.audit import AuditRepository

        audit_repo = AuditRepository(db_pool)

        # Create memory
        memory = await repo.create(
            username=f"{web_prefix}User",
            type="experience",
            content="Original content",
            tags=["restore-test"],
            importance=5,
            user_id=user["id"],
            organization_id=org["id"],
        )

        # Log creation with snapshot (version 1)
        await audit_repo.log(
            memory_id=memory["id"],
            action_type="create",
            user_id=user["id"],
            organization_id=org["id"],
            new_values={"content": "Original content"},
            version=memory["version"],
            snapshot={
                "content": "Original content",
                "tags": ["restore-test"],
                "importance": 5,
                "metadata": None,
                "related_memory_ids": [],
                "shared": False,
            },
        )

        # Edit memory (creates version 2)
        updated = await repo.update(
            memory_id=memory["id"],
            content="Edited content",
            tags=["restore-test", "edited"],
            importance=7,
            organization_id=org["id"],
            user_id=user["id"],
        )

        await audit_repo.log(
            memory_id=memory["id"],
            action_type="update",
            user_id=user["id"],
            organization_id=org["id"],
            changed_fields=["content", "tags", "importance"],
            old_values={"content": "Original content"},
            new_values={"content": "Edited content"},
            version=updated["version"],
            snapshot={
                "content": "Edited content",
                "tags": ["restore-test", "edited"],
                "importance": 7,
                "metadata": None,
                "related_memory_ids": [],
                "shared": False,
            },
        )

        # Restore to version 1
        resp = await client.post(
            f"/memories/{memory['id']}/restore/1",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert f"/memories/{memory['id']}" in resp.headers["location"]

        # Verify content was restored
        restored = await repo.get_accessible(memory["id"], user["id"], org["id"])
        assert restored["content"] == "Original content"

    async def test_restore_not_found_memory(self, client):
        resp = await client.post(
            f"/memories/{uuid4()}/restore/1",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_restore_missing_csrf_fails(self, client, web_memory):
        resp = await client.post(
            f"/memories/{web_memory['id']}/restore/1",
            data={},
            follow_redirects=False,
        )
        assert resp.status_code == 403

    async def test_restore_other_user_returns_403(self, client, other_user_memory):
        resp = await client.post(
            f"/memories/{other_user_memory['id']}/restore/1",
            data=_csrf_data(client),
            follow_redirects=False,
        )
        assert resp.status_code == 403


# ============================================================================
# Content-size cap (web create + edit forms)
# ============================================================================


class TestMemoryContentLimitWeb:
    """The 40,000-char cap is enforced on the HTML form write surface."""

    async def test_create_accepts_exactly_the_limit(
        self, client, db_pool, web_user
    ):
        user, _org, _token = web_user
        content = "x" * MAX_MEMORY_CONTENT_CHARS

        resp = await client.post(
            "/memories/new",
            data=_csrf_data(
                client,
                {
                    "type": "experience",
                    "content": content,
                    "tags": "content-limit",
                    "importance": "5",
                },
            ),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        async with db_pool.acquire() as conn:
            stored = await conn.fetchval(
                "SELECT content FROM memories WHERE user_id = $1 "
                "AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1",
                str(user["id"]),
            )
        assert stored == content
        assert len(stored) == MAX_MEMORY_CONTENT_CHARS

    async def test_create_over_limit_returns_actionable_400(
        self, client, db_pool, web_user
    ):
        user, _org, _token = web_user
        content = "x" * (MAX_MEMORY_CONTENT_CHARS + 1)

        resp = await client.post(
            "/memories/new",
            data=_csrf_data(
                client,
                {"type": "experience", "content": content, "importance": "5"},
            ),
            follow_redirects=False,
        )

        assert resp.status_code == 400
        assert f"{MAX_MEMORY_CONTENT_CHARS + 1:,}" in resp.text
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in resp.text
        assert "store_user_file" in resp.text

        async with db_pool.acquire() as conn:
            stored = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE user_id = $1 "
                "AND char_length(content) > $2",
                str(user["id"]),
                MAX_MEMORY_CONTENT_CHARS,
            )
        assert stored == 0

    async def test_edit_accepts_exactly_the_limit(
        self, client, db_pool, web_user, web_memory
    ):
        _user, org, _token = web_user
        content = "x" * MAX_MEMORY_CONTENT_CHARS

        resp = await client.post(
            f"/memories/{web_memory['id']}/edit",
            data=_csrf_data(
                client,
                {"content": content, "tags": "content-limit", "importance": "5"},
            ),
            follow_redirects=False,
        )

        assert resp.status_code == 303
        updated = await MemoryRepository(db_pool).get(
            web_memory["id"], organization_id=org["id"]
        )
        assert updated["content"] == content
        assert len(updated["content"]) == MAX_MEMORY_CONTENT_CHARS

    async def test_edit_over_limit_returns_actionable_400_and_leaves_row(
        self, client, db_pool, web_user, web_memory
    ):
        _user, org, _token = web_user
        original = web_memory["content"]

        resp = await client.post(
            f"/memories/{web_memory['id']}/edit",
            data=_csrf_data(
                client,
                {
                    "content": "x" * (MAX_MEMORY_CONTENT_CHARS + 1),
                    "tags": "should-not-apply",
                    "importance": "9",
                },
            ),
            follow_redirects=False,
        )

        assert resp.status_code == 400
        assert f"{MAX_MEMORY_CONTENT_CHARS + 1:,}" in resp.text
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in resp.text
        assert "store_user_file" in resp.text

        stored = await MemoryRepository(db_pool).get(
            web_memory["id"], organization_id=org["id"]
        )
        assert stored["content"] == original
        assert "should-not-apply" not in stored["tags"]
