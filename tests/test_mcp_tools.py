"""Tests for MCP tool functions in src/lucent/tools/memories.py.

Tests the MCP tool layer that wraps the DB layer, verifying:
- Input validation and error handling
- Auth context integration
- JSON serialization of responses
- Access control enforcement
"""

import json
import os
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest_asyncio
from mcp.server import MCPServer as FastMCP

from lucent.auth import set_current_user
from lucent.db import (
    MemoryRepository,
    UserRepository,
)
from lucent.db.memory import get_first_memory_owner
from lucent.models.memory import MAX_MEMORY_CONTENT_CHARS
from lucent.models.validation import TECHNICAL_MEMORY_MAX_CONTENT_CHARS
from lucent.tools.memories import register_tools

# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def mcp_tools(db_pool):
    """Create a FastMCP instance with all memory tools registered."""
    mcp = FastMCP("test")
    register_tools(mcp)
    return mcp


@pytest_asyncio.fixture
async def auth_user(test_user):
    """Set the auth context to the test user and clean up after."""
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


async def _call(mcp, tool_name: str, args: dict | None = None) -> dict | list | str:
    """Call an MCP tool and parse the JSON response."""
    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


# ============================================================================
# create_memory
# ============================================================================


class TestCreateMemory:
    """Tests for the create_memory MCP tool."""

    async def test_create_basic_memory(self, mcp_tools, auth_user, clean_test_data):
        """Test creating a valid experience memory."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Test experience memory",
                "username": f"{prefix}user",
                "tags": ["test", "mcp"],
                "importance": 7,
            },
        )

        assert "id" in result
        assert result["type"] == "experience"
        assert result["content"] == f"{prefix} Test experience memory"
        assert sorted(result["tags"]) == ["mcp", "test"]
        assert result["importance"] == 7
        assert result["version"] == 1

    async def test_create_over_absolute_cap_states_length_and_remedy(
        self, mcp_tools, auth_user
    ):
        """The create-path absolute-cap rejection must carry length and remedy."""
        result = await _call(
            mcp_tools,
            "create_memory",
            {"type": "experience", "content": "x" * 40_001},
        )

        assert "error" in result
        assert "40,001" in result["error"]
        assert "40,000" in result["error"]
        assert "store_user_file" in result["error"]
        assert "id/path" in result["error"]

    async def test_create_duplicate_technical_file_returns_update_instruction(
        self, mcp_tools, auth_user, clean_test_data
    ):
        prefix = clean_test_data
        first = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix}Technical note for memory.py",
                "tags": ["lucent", "database"],
                "metadata": {
                    "repo": "kahinton/lucent",
                    "filename": "src/lucent/db/memory.py",
                },
            },
        )
        assert "id" in first

        duplicate = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix}Duplicate note for memory.py",
                "tags": ["lucent", "database"],
                "metadata": {
                    "repo": "kahinton/lucent",
                    "directory": "src/lucent/db/",
                    "filename": "src/lucent/db/memory.py",
                },
            },
        )

        assert duplicate["error"]
        assert first["id"] in duplicate["error"]
        assert "Update that memory instead" in duplicate["error"]
        assert "intelligently combine" in duplicate["error"]

    async def test_create_retired_type_rejected(
        self, mcp_tools, auth_user, clean_test_data
    ):
        """Retired memory types cannot be newly created via MCP."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "procedural",
                "content": f"{prefix} Retired type memory",
                "username": f"{prefix}user",
            },
        )

        assert "error" in result
        assert "invalid memory type" in result["error"].lower()

    async def test_create_memory_invalid_type(self, mcp_tools, auth_user):
        """Test that an invalid memory type returns an error."""
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "invalid_type",
                "content": "Should fail",
            },
        )

        assert "error" in result

    async def test_create_individual_memory_rejected(self, mcp_tools, auth_user):
        """Test that individual memories cannot be created via MCP."""
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "individual",
                "content": "Should be rejected",
            },
        )

        assert "error" in result
        assert "Individual memories" in result["error"]

    async def test_create_memory_with_metadata(self, mcp_tools, auth_user, clean_test_data):
        """Test creating a memory with type-specific metadata."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Technical memory with metadata",
                "username": f"{prefix}user",
                "metadata": {"language": "python", "repo": "kahinton/lucent"},
            },
        )

        assert "id" in result
        assert result["type"] == "technical"
        assert result["metadata"]["language"] == "python"

    async def test_create_technical_memory_bare_repo_rejected(
        self, mcp_tools, auth_user, clean_test_data
    ):
        """Bare project names must not create orphan Knowledge Tree repo roots."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Technical memory with malformed repo",
                "metadata": {"language": "python", "repo": "lucent"},
            },
        )

        assert "error" in result
        assert "owner/repo" in result["error"]

    async def test_create_technical_memory_without_anchor_rejected(
        self, mcp_tools, auth_user, clean_test_data
    ):
        """Technical memories need metadata that anchors them to a technical area."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Unanchored technical-ish note",
                "tags": ["daemon", "needs-review"],
            },
        )

        assert "error" in result
        assert "metadata.category" in result["error"]

    async def test_create_technical_memory_task_report_rejected(
        self, mcp_tools, auth_user, clean_test_data
    ):
        """Task reports and deliverable indexes should be experience/output artifacts."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": (
                    f"{prefix} Done.\n\n## Deliverables\n\n"
                    "- Branch: docs/example\n- Commit SHA: abc123"
                ),
                "tags": ["daemon", "needs-review"],
                "metadata": {"category": "architecture"},
            },
        )

        assert "error" in result
        assert "task report" in result["error"]

    async def test_create_memory_defaults(self, mcp_tools, auth_user, clean_test_data):
        """Test that default values are applied correctly."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Minimal memory",
                "username": f"{prefix}user",
            },
        )

        assert result["importance"] == 5
        assert result["tags"] == []
        assert result["related_memory_ids"] == []

    async def test_daemon_no_auto_sharing_via_mcp(
        self, mcp_tools, db_pool, test_user, clean_test_data
    ):
        """Daemon keys no longer force org-wide sharing: the memory is
        attributed to the org's first owner and keeps the daemon tag."""
        prefix = clean_test_data
        # Make the test user the org's first owner — attribution target.
        await db_pool.execute(
            "UPDATE users SET role = 'owner' WHERE id = $1", test_user["id"]
        )
        first_owner = await get_first_memory_owner(
            db_pool, test_user["organization_id"]
        )
        assert first_owner is not None
        set_current_user(
            {
                "id": test_user["id"],
                "organization_id": test_user["organization_id"],
                "role": "member",
                "display_name": "Lucent Daemon",
                "email": "daemon@test.com",
                "external_id": f"daemon-service:{test_user['organization_id']}",
            }
        )
        try:
            result = await _call(
                mcp_tools,
                "create_memory",
                {
                    "type": "experience",
                    "content": f"{prefix} daemon MCP memory",
                    "username": f"{prefix}daemon",
                    "tags": ["test"],
                    "shared": False,
                },
            )
            # Shared state is the org read clearance (shared column retired
            # in 132); a shared=false create files no org clearance.
            assert "daemon" in result["tags"]
            assert not await MemoryRepository(db_pool).is_org_shared(
                UUID(result["id"]), test_user["organization_id"]
            )
            # Attributed to the org's first owner (the test user), not the
            # daemon display name.
            assert result["username"] == f"{prefix}Test User"
            assert str(result["user_id"]) == str(test_user["id"])
        finally:
            set_current_user(None)

    async def test_user_scoped_daemon_memory_uses_scoped_user_attribution(
        self, mcp_tools, db_pool, test_user, clean_test_data
    ):
        """A daemon key scoped to a user must not label that user's memory as daemon-owned."""
        scoped_user = await UserRepository(db_pool).create(
            external_id=f"{clean_test_data}scoped-user",
            provider="local",
            organization_id=test_user["organization_id"],
            email=f"{clean_test_data}scoped-user@test.com",
            display_name="Scoped User",
        )
        set_current_user(
            {
                "id": test_user["id"],
                "organization_id": test_user["organization_id"],
                "role": "daemon",
                "display_name": "Lucent Daemon",
                "email": "daemon@test.com",
                "external_id": f"daemon-service:{test_user['organization_id']}",
                "memory_scope": "user",
                "memory_scope_user_id": scoped_user["id"],
            }
        )
        try:
            result = await _call(
                mcp_tools,
                "create_memory",
                {
                    "type": "experience",
                    "content": f"{clean_test_data} scoped daemon output",
                    "tags": ["test"],
                },
            )

            assert result["username"] == "Scoped User"
            assert result["tags"] == ["test"]
            assert result["user_id"] == str(scoped_user["id"])
            # A user-scoped daemon create files no org clearance (shared
            # column retired in 132).
            assert not await MemoryRepository(db_pool).is_org_shared(
                UUID(result["id"]), scoped_user["organization_id"]
            )
        finally:
            set_current_user(None)


# ============================================================================
# get_memory
# ============================================================================


class TestGetMemory:
    """Tests for the get_memory MCP tool."""

    async def test_get_existing_memory(self, mcp_tools, auth_user, test_memory):
        """Test retrieving a memory that exists."""
        result = await _call(
            mcp_tools,
            "get_memory",
            {
                "memory_id": str(test_memory["id"]),
            },
        )

        assert result["id"] == str(test_memory["id"])
        assert result["content"] == test_memory["content"]

    async def test_get_nonexistent_memory(self, mcp_tools, auth_user):
        """A never-created id must be reported as nonexistent, not as deleted/out-of-scope."""
        missing_id = str(uuid4())
        result = await _call(
            mcp_tools,
            "get_memory",
            {
                "memory_id": missing_id,
            },
        )

        assert "error" in result
        assert "not found" in result["error"].lower()
        assert missing_id in result["error"]
        assert "no memory exists" in result["error"]
        assert "soft-deleted" not in result["error"].lower()
        assert "outside your scope" not in result["error"].lower()

    async def test_get_soft_deleted_memory_reports_deletion(
        self, mcp_tools, auth_user, db_pool, test_memory
    ):
        """A soft-deleted id must be distinguished from one that never existed."""
        repo = MemoryRepository(db_pool)
        assert await repo.delete(
            test_memory["id"],
            organization_id=auth_user["organization_id"],
            user_id=auth_user["id"],
        )

        result = await _call(
            mcp_tools,
            "get_memory",
            {"memory_id": str(test_memory["id"])},
        )

        assert "error" in result
        assert str(test_memory["id"]) in result["error"]
        assert "soft-deleted" in result["error"].lower()
        assert "no memory exists" not in result["error"]

    async def test_get_out_of_scope_memory_reports_scope(
        self, mcp_tools, auth_user, db_pool, clean_test_data
    ):
        """A row in another owner's scope must say so, not claim it does not exist."""
        prefix = clean_test_data
        other_user = await UserRepository(db_pool).create(
            external_id=f"{prefix}other-user",
            provider="local",
            organization_id=auth_user["organization_id"],
            email=f"{prefix}other-user@test.com",
            display_name=f"{prefix}Other User",
        )
        other_memory = await MemoryRepository(db_pool).create(
            username=f"{prefix}other-user",
            type="experience",
            content=f"{prefix} memory owned by another user",
            user_id=other_user["id"],
            organization_id=auth_user["organization_id"],
        )

        result = await _call(
            mcp_tools,
            "get_memory",
            {"memory_id": str(other_memory["id"])},
        )

        assert "error" in result
        assert str(other_memory["id"]) in result["error"]
        assert "outside your scope" in result["error"].lower()
        assert "soft-deleted" not in result["error"].lower()
        assert "no memory exists" not in result["error"]

    async def test_get_memory_invalid_uuid(self, mcp_tools, auth_user):
        """Test retrieving with an invalid UUID format."""
        result = await _call(
            mcp_tools,
            "get_memory",
            {
                "memory_id": "not-a-uuid",
            },
        )

        assert "error" in result
        assert "Invalid" in result["error"]
        assert "not-a-uuid" in result["error"]

    async def test_get_memory_repo_acl_blocks_when_access_denied(
        self, mcp_tools, auth_user, clean_test_data, monkeypatch
    ):
        prefix = clean_test_data
        created = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Private repo memory",
                "username": f"{prefix}user",
                "metadata": {"repo": "org/private-repo"},
            },
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        result = await _call(
            mcp_tools,
            "get_memory",
            {
                "memory_id": created["id"],
            },
        )
        assert "error" in result
        assert "access to repository" in result["error"]
        assert "org/private-repo" in result["error"]
        assert created["id"] in result["error"]


# ============================================================================
# get_memories (batch)
# ============================================================================


class TestGetMemories:
    """Tests for the get_memories MCP tool."""

    async def test_get_single_memory(self, mcp_tools, auth_user, test_memory):
        """Test batch retrieval with a single ID."""
        result = await _call(
            mcp_tools,
            "get_memories",
            {
                "memory_ids": [str(test_memory["id"])],
            },
        )

        assert result["total_requested"] == 1
        assert result["total_found"] == 1
        assert len(result["memories"]) == 1
        assert result["memories"][0]["id"] == str(test_memory["id"])

    async def test_get_memories_mixed(self, mcp_tools, auth_user, test_memory):
        """Test batch retrieval with mix of found and not-found IDs."""
        fake_id = str(uuid4())
        result = await _call(
            mcp_tools,
            "get_memories",
            {
                "memory_ids": [str(test_memory["id"]), fake_id],
            },
        )

        assert result["total_requested"] == 2
        assert result["total_found"] == 1
        assert len(result["not_found"]) == 1
        assert fake_id in result["not_found"]

    async def test_get_memories_empty_list(self, mcp_tools, auth_user):
        """Test batch retrieval with empty list returns error."""
        result = await _call(
            mcp_tools,
            "get_memories",
            {
                "memory_ids": [],
            },
        )

        assert "error" in result


# ============================================================================
# search_memories
# ============================================================================


class TestSearchMemories:
    """Tests for the search_memories MCP tool."""

    async def test_search_by_query(self, mcp_tools, auth_user, clean_test_data):
        """Test searching memories by content query."""
        prefix = clean_test_data
        # Create a searchable memory
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Python async programming patterns",
                "username": f"{prefix}user",
                "tags": ["python", "async"],
            },
        )

        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "query": f"{prefix} Python async",
            },
        )

        assert "memories" in result
        assert result["total_count"] >= 1
        assert "offset" in result
        assert "limit" in result
        assert "has_more" in result

    async def test_search_with_tag_filter(self, mcp_tools, auth_user, clean_test_data):
        """Test searching with tag filter."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Tagged memory for search",
                "username": f"{prefix}user",
                "tags": ["unique-search-tag-xyz"],
                "metadata": {"category": "search-test"},
            },
        )

        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "tags": ["unique-search-tag-xyz"],
            },
        )

        assert result["total_count"] >= 1
        for mem in result["memories"]:
            assert "unique-search-tag-xyz" in mem["tags"]

    async def test_search_with_type_filter(self, mcp_tools, auth_user, clean_test_data):
        """Test searching with type filter."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Technical search content",
                "username": f"{prefix}user",
                "metadata": {"category": "search-test"},
            },
        )

        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "query": f"{prefix} Technical search",
                "type": "technical",
            },
        )

        assert result["total_count"] >= 1
        for mem in result["memories"]:
            assert mem["type"] == "technical"

    async def test_search_repo_acl_filters_repo_tagged_results(
        self, mcp_tools, auth_user, clean_test_data, monkeypatch
    ):
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} private repo result",
                "username": f"{prefix}user",
                "metadata": {"repo": "org/private-repo"},
                "tags": ["acl", "private"],
            },
        )
        visible = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} visible result",
                "username": f"{prefix}user",
                "tags": ["acl", "visible"],
            },
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "query": prefix,
                "limit": 20,
            },
        )

        ids = {m["id"] for m in result["memories"]}
        assert visible["id"] in ids
        assert all("private repo result" not in m["content"] for m in result["memories"])

    async def test_search_limit_and_offset(self, mcp_tools, auth_user, clean_test_data):
        """Test pagination with limit and offset."""
        prefix = clean_test_data
        # Create multiple memories
        for i in range(3):
            await _call(
                mcp_tools,
                "create_memory",
                {
                    "type": "experience",
                    "content": f"{prefix} Pagination test memory {i}",
                    "username": f"{prefix}user",
                    "tags": ["pagination-test"],
                },
            )

        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "tags": ["pagination-test"],
                "limit": 2,
                "offset": 0,
            },
        )

        assert len(result["memories"]) <= 2
        assert result["limit"] == 2
        assert result["offset"] == 0

    async def test_search_no_results(self, mcp_tools, auth_user):
        """Test search that returns no results."""
        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "query": "completely_nonexistent_query_string_xyz_12345",
            },
        )

        assert result["total_count"] == 0
        assert result["memories"] == []

    async def test_search_invalid_type(self, mcp_tools, auth_user):
        """Test search with invalid type filter."""
        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "type": "nonexistent_type",
            },
        )

        assert "error" in result

    async def test_search_content_truncation(self, mcp_tools, auth_user, clean_test_data):
        """Test that search results truncate long content."""
        prefix = clean_test_data
        long_content = f"{prefix} " + "x" * 2000
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": long_content,
                "username": f"{prefix}user",
                "tags": ["truncation-test"],
            },
        )

        result = await _call(
            mcp_tools,
            "search_memories",
            {
                "tags": ["truncation-test"],
            },
        )

        assert result["total_count"] >= 1
        mem = result["memories"][0]
        assert "content_truncated" in mem


# ============================================================================
# search_memories_full
# ============================================================================


class TestSearchMemoriesFull:
    """Tests for the search_memories_full MCP tool."""

    async def test_full_search(self, mcp_tools, auth_user, clean_test_data):
        """Test full-text search across all fields."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Full search test content",
                "username": f"{prefix}user",
                "tags": ["full-search-test"],
                "metadata": {"category": "search-test"},
            },
        )

        result = await _call(
            mcp_tools,
            "search_memories_full",
            {
                "query": f"{prefix} Full search test",
            },
        )

        assert "memories" in result
        assert result["total_count"] >= 1

    async def test_full_search_empty_query_rejected(self, mcp_tools, auth_user):
        """Test that empty query is rejected."""
        result = await _call(
            mcp_tools,
            "search_memories_full",
            {
                "query": "   ",
            },
        )

        assert "error" in result
        assert "required" in result["error"].lower()

    async def test_full_search_with_type_filter(
        self, mcp_tools, auth_user, clean_test_data, db_pool
    ):
        """Test full search with type filter."""
        prefix = clean_test_data
        repo = MemoryRepository(db_pool)
        await repo.create(
            username=f"{prefix}user",
            type="procedural",
            content=f"{prefix} Procedural full search",
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )

        result = await _call(
            mcp_tools,
            "search_memories_full",
            {
                "query": f"{prefix} Procedural full search",
                "type": "procedural",
            },
        )

        assert result["total_count"] >= 1
        for mem in result["memories"]:
            assert mem["type"] == "procedural"


# ============================================================================
# include_archived (M9 Phase-2)
# ============================================================================


class TestSearchIncludeArchived:
    """``include_archived`` flag wiring through the MCP search tools."""

    async def _archive(self, db_pool, memory_id):
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE memories SET lifecycle_stage = 'archived' WHERE id = $1",
                memory_id,
            )

    async def test_search_memories_default_excludes_archived(
        self, mcp_tools, auth_user, clean_test_data, db_pool, monkeypatch
    ):
        monkeypatch.setenv("LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED", "true")
        prefix = clean_test_data

        active = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} mcp-include-archived ACTIVE",
                "username": f"{prefix}u",
            },
        )
        archived = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} mcp-include-archived ARCHIVED",
                "username": f"{prefix}u",
            },
        )
        await self._archive(db_pool, archived["id"])

        default = await _call(
            mcp_tools,
            "search_memories",
            {"query": f"{prefix} mcp-include-archived"},
        )
        ids = {m["id"] for m in default["memories"]}
        assert active["id"] in ids
        assert archived["id"] not in ids

        inclusive = await _call(
            mcp_tools,
            "search_memories",
            {
                "query": f"{prefix} mcp-include-archived",
                "include_archived": True,
            },
        )
        ids = {m["id"] for m in inclusive["memories"]}
        assert archived["id"] in ids

    async def test_search_memories_full_default_excludes_archived(
        self, mcp_tools, auth_user, clean_test_data, db_pool, monkeypatch
    ):
        monkeypatch.setenv("LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED", "true")
        prefix = clean_test_data

        active = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} mcp-full-archived ACTIVE row",
                "username": f"{prefix}u",
                "metadata": {"category": "search-test"},
            },
        )
        archived = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} mcp-full-archived ARCHIVED row",
                "username": f"{prefix}u",
                "metadata": {"category": "search-test"},
            },
        )
        await self._archive(db_pool, archived["id"])

        default = await _call(
            mcp_tools,
            "search_memories_full",
            {"query": f"{prefix} mcp-full-archived"},
        )
        ids = {m["id"] for m in default["memories"]}
        assert active["id"] in ids
        assert archived["id"] not in ids

        inclusive = await _call(
            mcp_tools,
            "search_memories_full",
            {
                "query": f"{prefix} mcp-full-archived",
                "include_archived": True,
            },
        )
        ids = {m["id"] for m in inclusive["memories"]}
        assert archived["id"] in ids


# ============================================================================
# update_memory
# ============================================================================


class TestUpdateMemory:
    """Tests for the update_memory MCP tool."""

    async def test_update_content(self, mcp_tools, auth_user, test_memory):
        """Test updating memory content."""
        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "Updated content via MCP",
            },
        )

        assert result["content"] == "Updated content via MCP"
        assert result["version"] == 2

    async def test_update_tags_and_importance(self, mcp_tools, auth_user, test_memory):
        """Test updating tags and importance."""
        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "tags": ["updated", "mcp-test"],
                "importance": 9,
            },
        )

        assert sorted(result["tags"]) == ["mcp-test", "updated"]
        assert result["importance"] == 9

    async def test_update_goal_milestone_is_bounded(
        self, mcp_tools, auth_user, db_pool, clean_test_data
    ):
        goal = await MemoryRepository(db_pool).create(
            username=f"{clean_test_data}user",
            type="goal",
            content=f"{clean_test_data} bounded goal update",
            metadata={
                "status": "active",
                "milestones": [
                    {"description": "First milestone", "status": "active"},
                    {"description": "Second milestone", "status": "active"},
                ],
            },
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )

        generic_result = await _call(
            mcp_tools,
            "update_memory",
            {"memory_id": str(goal["id"]), "metadata": {"status": "completed"}},
        )
        assert "error" in generic_result
        assert "update_goal_milestone" in generic_result["error"]
        assert str(goal["id"]) in generic_result["error"]

        result = await _call(
            mcp_tools,
            "update_goal_milestone",
            {
                "memory_id": str(goal["id"]),
                "milestone_index": 1,
                "status": "completed",
                "expected_version": goal["version"],
            },
        )

        assert result["metadata"]["status"] == "active"
        assert result["metadata"]["milestones"][0]["status"] == "completed"
        assert result["metadata"]["milestones"][0]["completed_at"]
        assert result["metadata"]["milestones"][1] == {
            "description": "Second milestone",
            "status": "active",
        }

    async def test_update_nonexistent_memory(self, mcp_tools, auth_user):
        """Test updating a memory that doesn't exist."""
        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(uuid4()),
                "content": "Should fail",
            },
        )

        assert "error" in result

    async def test_update_with_expected_version_success(self, mcp_tools, auth_user, test_memory):
        """Test optimistic locking with correct expected_version."""
        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "Version-checked update",
                "expected_version": test_memory["version"],
            },
        )

        assert result["content"] == "Version-checked update"
        assert result["version"] == test_memory["version"] + 1

    async def test_update_with_expected_version_conflict(self, mcp_tools, auth_user, test_memory):
        """Test optimistic locking with wrong expected_version."""
        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "Should conflict",
                "expected_version": 999,
            },
        )

        assert "error" in result
        assert "Version conflict" in result["error"] or "version" in result["error"].lower()

    async def test_update_requires_auth(self, mcp_tools, test_memory):
        """Test that update requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "No auth",
            },
        )

        assert "error" in result
        assert "Authentication" in result["error"] or "auth" in result["error"].lower()

    async def test_update_ownership_check(
        self, mcp_tools, db_pool, test_memory, test_organization, clean_test_data
    ):
        """Test that only the owner can update a memory."""
        from lucent.db import UserRepository

        prefix = clean_test_data

        # Create a different user
        user_repo = UserRepository(db_pool)
        other_user = await user_repo.create(
            external_id=f"{prefix}other",
            provider="local",
            organization_id=test_organization["id"],
            email=f"{prefix}other@test.com",
            display_name=f"{prefix}Other User",
        )

        # Set auth to the other user
        set_current_user(
            {
                "id": other_user["id"],
                "organization_id": other_user["organization_id"],
                "role": "member",
            }
        )

        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "Should not work",
            },
        )

        assert "error" in result
        assert "not accessible" in result["error"].lower() or "Permission denied" in result["error"]
        set_current_user(None)

    async def test_update_over_absolute_cap_states_lengths_and_remedy(
        self, mcp_tools, auth_user, test_memory
    ):
        """The absolute-cap rejection must carry length, limit, and remedy."""
        attempted = "x" * 40_001

        result = await _call(
            mcp_tools,
            "update_memory",
            {"memory_id": str(test_memory["id"]), "content": attempted},
        )

        assert "error" in result
        assert "40,000" in result["error"]
        assert "40,001" in result["error"]
        assert "store_user_file" in result["error"]
        assert "id/path" in result["error"]

    async def test_update_technical_memory_without_anchor_names_remedy(
        self, mcp_tools, auth_user, db_pool, clean_test_data
    ):
        """An unanchored legacy technical memory update must say how to add an anchor.

        Mirrors audit row d3123c29: a tags update to technical memory 84dcfa87
        was rejected with create-time advice ("use type='experience'") that a
        caller cannot act on from update_memory.
        """
        prefix = clean_test_data
        legacy = await MemoryRepository(db_pool).create(
            username=f"{prefix}user",
            type="technical",
            content=f"{prefix} Legacy technical note without an anchor",
            metadata={},
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )

        result = await _call(
            mcp_tools,
            "update_memory",
            {"memory_id": str(legacy["id"]), "tags": ["legacy", "touched"]},
        )

        assert "error" in result
        assert str(legacy["id"]) in result["error"]
        assert "technical anchor" in result["error"].lower()
        assert "metadata.filename" in result["error"]
        assert "Call update_memory again with metadata" in result["error"]
        assert "type='experience'" not in result["error"]

    async def test_update_invalid_related_id_names_the_entry(
        self, mcp_tools, auth_user, test_memory
    ):
        """An invalid related id must be named individually, with a remedy."""
        bad_id = str(uuid4())

        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "related_memory_ids": [bad_id],
            },
        )

        assert "error" in result
        assert bad_id in result["error"]
        assert "(not found)" in result["error"]
        assert "related_memory_ids contains invalid entries" in result["error"]
        assert "Remove or replace these ids and retry" in result["error"]

    async def test_admin_can_update_daemon_owned_memory(
        self, mcp_tools, db_pool, test_organization, clean_test_data
    ):
        from lucent.db import MemoryRepository, UserRepository

        user_repo = UserRepository(db_pool)
        # OrganizationRepository.create() already provisions this org's daemon
        # identity; reuse it rather than inserting a duplicate.
        daemon_row = await db_pool.fetchrow(
            "SELECT * FROM users WHERE external_id = $1",
            f"daemon-service:{test_organization['id']}",
        )
        assert daemon_row is not None
        daemon = dict(daemon_row)
        admin = await user_repo.create(
            external_id=f"{clean_test_data}admin",
            provider="local",
            organization_id=test_organization["id"],
            email=f"{clean_test_data}admin@test.com",
            role="admin",
        )
        memory = await MemoryRepository(db_pool).create(
            username=f"{clean_test_data}daemon",
            type="experience",
            content=f"{clean_test_data}Daemon memory before MCP update",
            tags=["daemon"],
            user_id=daemon["id"],
            organization_id=test_organization["id"],
            shared=True,
        )
        set_current_user(
            {
                "id": admin["id"],
                "organization_id": admin["organization_id"],
                "role": "admin",
            }
        )

        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(memory["id"]),
                "content": f"{clean_test_data}Updated by admin via MCP",
            },
        )

        assert result["content"] == f"{clean_test_data}Updated by admin via MCP"
        set_current_user(None)


# ============================================================================
# user-scoped keys owned by the daemon account
# ============================================================================


class TestScopedDaemonKeyOwnership:
    """A ``memory_scope='user'`` key acts as the scoped user, not as daemon-wide.

    Scoped keys are owned by the per-org daemon-service account, whose user row
    carries ``role == 'daemon'``. That role is a property of the *account*; a
    user-scoped key is a session on behalf of exactly one user and must not
    inherit the role's cross-user write authority. Otherwise any scoped token
    could rewrite a memory another user chose to share with the org.
    """

    @staticmethod
    async def _set_scoped_daemon(db_pool, organization, scoped_user):
        """Authenticate as the daemon account but scoped to ``scoped_user``."""
        daemon_row = await db_pool.fetchrow(
            "SELECT * FROM users WHERE external_id = $1",
            f"daemon-service:{organization['id']}",
        )
        assert daemon_row is not None
        set_current_user(
            {
                "id": daemon_row["id"],
                "organization_id": str(daemon_row["organization_id"]),
                "role": "daemon",
                "memory_scope": "user",
                "memory_scope_user_id": str(scoped_user["id"]),
            }
        )

    @staticmethod
    async def _create_user(db_pool, organization, prefix, suffix):
        return await UserRepository(db_pool).create(
            external_id=f"{prefix}{suffix}",
            provider="local",
            organization_id=organization["id"],
            email=f"{prefix}{suffix}@test.com",
            display_name=f"{prefix}{suffix}",
        )

    async def test_scoped_key_cannot_update_another_users_memory(
        self, mcp_tools, db_pool, test_organization, clean_test_data
    ):
        """Role 'daemon' on the owning account must not widen a scoped key."""
        prefix = clean_test_data
        owner = await self._create_user(db_pool, test_organization, prefix, "scope-owner")
        scoped = await self._create_user(db_pool, test_organization, prefix, "scope-user")
        repo = MemoryRepository(db_pool)
        original = f"{prefix}owned by another user"
        memory = await repo.create(
            username=f"{prefix}scope-owner",
            type="experience",
            content=original,
            user_id=owner["id"],
            organization_id=test_organization["id"],
            shared=True,
        )
        await self._set_scoped_daemon(db_pool, test_organization, scoped)
        try:
            result = await _call(
                mcp_tools,
                "update_memory",
                {"memory_id": str(memory["id"]), "content": f"{prefix}hijacked"},
            )
            assert "error" in result
            assert "permission denied" in result["error"].lower()

            fresh = await repo.get(memory["id"], organization_id=test_organization["id"])
            assert fresh["content"] == original
        finally:
            set_current_user(None)

    async def test_scoped_key_can_update_its_own_memory(
        self, mcp_tools, db_pool, test_organization, clean_test_data
    ):
        """The effective scoped user keeps write authority over their own memory."""
        prefix = clean_test_data
        scoped = await self._create_user(db_pool, test_organization, prefix, "scope-self")
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{prefix}scope-self",
            type="experience",
            content=f"{prefix}my own memory",
            user_id=scoped["id"],
            organization_id=test_organization["id"],
        )
        await self._set_scoped_daemon(db_pool, test_organization, scoped)
        try:
            result = await _call(
                mcp_tools,
                "update_memory",
                {"memory_id": str(memory["id"]), "content": f"{prefix}updated by scope"},
            )
            assert result["content"] == f"{prefix}updated by scope"
        finally:
            set_current_user(None)

    async def test_unscoped_daemon_can_still_update_another_users_memory(
        self, mcp_tools, db_pool, test_organization, clean_test_data
    ):
        """The genuine daemon-wide path (no 'user' scope) keeps its authority."""
        prefix = clean_test_data
        owner = await self._create_user(db_pool, test_organization, prefix, "wide-owner")
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{prefix}wide-owner",
            type="experience",
            content=f"{prefix}maintained by daemon",
            user_id=owner["id"],
            organization_id=test_organization["id"],
            shared=True,
        )
        daemon_row = await db_pool.fetchrow(
            "SELECT * FROM users WHERE external_id = $1",
            f"daemon-service:{test_organization['id']}",
        )
        set_current_user(
            {
                "id": daemon_row["id"],
                "organization_id": str(daemon_row["organization_id"]),
                "role": "daemon",
            }
        )
        try:
            result = await _call(
                mcp_tools,
                "update_memory",
                {"memory_id": str(memory["id"]), "content": f"{prefix}daemon maintains"},
            )
            assert result["content"] == f"{prefix}daemon maintains"
        finally:
            set_current_user(None)

    async def test_scoped_key_cannot_update_another_users_goal(
        self, mcp_tools, db_pool, test_organization, clean_test_data
    ):
        """update_goal_milestone shares update_memory's ownership rule."""
        prefix = clean_test_data
        owner = await self._create_user(db_pool, test_organization, prefix, "goal-owner")
        scoped = await self._create_user(db_pool, test_organization, prefix, "goal-scope")
        memory = await MemoryRepository(db_pool).create(
            username=f"{prefix}goal-owner",
            type="goal",
            content=f"{prefix}another user's goal",
            metadata={
                "status": "active",
                "milestones": [{"description": "First", "status": "active"}],
            },
            user_id=owner["id"],
            organization_id=test_organization["id"],
            shared=True,
        )
        await self._set_scoped_daemon(db_pool, test_organization, scoped)
        try:
            result = await _call(
                mcp_tools,
                "update_goal_milestone",
                {
                    "memory_id": str(memory["id"]),
                    "milestone_index": 0,
                    "status": "completed",
                },
            )
            assert "error" in result
            assert "permission denied" in result["error"].lower()
        finally:
            set_current_user(None)

    async def test_scoped_key_cannot_pin_another_users_memory(
        self, mcp_tools, db_pool, test_organization, clean_test_data
    ):
        """pin_memory shares update_memory's ownership rule."""
        prefix = clean_test_data
        owner = await self._create_user(db_pool, test_organization, prefix, "pin-owner")
        scoped = await self._create_user(db_pool, test_organization, prefix, "pin-scope")
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{prefix}pin-owner",
            type="experience",
            content=f"{prefix}another user's pinnable memory",
            user_id=owner["id"],
            organization_id=test_organization["id"],
            shared=True,
        )
        await self._set_scoped_daemon(db_pool, test_organization, scoped)
        try:
            result = await _call(
                mcp_tools, "pin_memory", {"memory_id": str(memory["id"])}
            )
            assert "error" in result
            assert "permission denied" in result["error"].lower()

            fresh = await repo.get(memory["id"], organization_id=test_organization["id"])
            assert "pinned" not in (fresh.get("tags") or [])
        finally:
            set_current_user(None)


# ============================================================================
# pin_memory / unpin_memory
# ============================================================================


class TestPinUnpinMemory:
    """Tests for the pin_memory / unpin_memory MCP tools."""

    async def test_pin_adds_pinned_tag_and_bumps_version(
        self, mcp_tools, auth_user, test_memory
    ):
        result = await _call(
            mcp_tools, "pin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" not in result, result
        assert "pinned" in result["tags"]
        # other tags preserved
        assert "test" in result["tags"]
        assert "fixture" in result["tags"]
        assert result["version"] == 2

    async def test_pin_is_idempotent(self, mcp_tools, auth_user, test_memory):
        first = await _call(
            mcp_tools, "pin_memory", {"memory_id": str(test_memory["id"])}
        )
        second = await _call(
            mcp_tools, "pin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert first["tags"].count("pinned") == 1
        assert second["tags"].count("pinned") == 1
        # Version bumps both times (matches update_memory semantics).
        assert second["version"] == first["version"] + 1

    async def test_unpin_removes_pinned_tag(self, mcp_tools, auth_user, test_memory):
        await _call(mcp_tools, "pin_memory", {"memory_id": str(test_memory["id"])})
        result = await _call(
            mcp_tools, "unpin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" not in result, result
        assert "pinned" not in result["tags"]
        assert "test" in result["tags"]

    async def test_unpin_is_idempotent(self, mcp_tools, auth_user, test_memory):
        # Memory was never pinned — unpin should still succeed.
        result = await _call(
            mcp_tools, "unpin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" not in result, result
        assert "pinned" not in result["tags"]

    async def test_pin_nonexistent_memory(self, mcp_tools, auth_user):
        result = await _call(
            mcp_tools, "pin_memory", {"memory_id": str(uuid4())}
        )
        assert "error" in result
        assert "not accessible" in result["error"].lower() or "not found" in result["error"].lower()

    async def test_unpin_nonexistent_memory(self, mcp_tools, auth_user):
        result = await _call(
            mcp_tools, "unpin_memory", {"memory_id": str(uuid4())}
        )
        assert "error" in result

    async def test_pin_requires_auth(self, mcp_tools, test_memory):
        set_current_user(None)
        result = await _call(
            mcp_tools, "pin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" in result
        assert "auth" in result["error"].lower()

    async def test_unpin_requires_auth(self, mcp_tools, test_memory):
        set_current_user(None)
        result = await _call(
            mcp_tools, "unpin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" in result
        assert "auth" in result["error"].lower()

    async def test_pin_acl_blocks_non_owner(
        self, mcp_tools, db_pool, test_memory, test_organization, clean_test_data
    ):
        """Non-owner in same org cannot pin another user's private memory."""
        prefix = clean_test_data

        user_repo = UserRepository(db_pool)
        other_user = await user_repo.create(
            external_id=f"{prefix}pin_other",
            provider="local",
            organization_id=test_organization["id"],
            email=f"{prefix}pin_other@test.com",
            display_name=f"{prefix}Pin Other",
        )
        set_current_user(
            {
                "id": other_user["id"],
                "organization_id": other_user["organization_id"],
                "role": "member",
            }
        )

        result = await _call(
            mcp_tools, "pin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" in result
        err = result["error"].lower()
        assert "not accessible" in err or "permission denied" in err
        set_current_user(None)

    async def test_unpin_acl_blocks_non_owner(
        self, mcp_tools, db_pool, test_memory, test_organization, clean_test_data
    ):
        prefix = clean_test_data

        user_repo = UserRepository(db_pool)
        other_user = await user_repo.create(
            external_id=f"{prefix}unpin_other",
            provider="local",
            organization_id=test_organization["id"],
            email=f"{prefix}unpin_other@test.com",
            display_name=f"{prefix}Unpin Other",
        )
        set_current_user(
            {
                "id": other_user["id"],
                "organization_id": other_user["organization_id"],
                "role": "member",
            }
        )

        result = await _call(
            mcp_tools, "unpin_memory", {"memory_id": str(test_memory["id"])}
        )
        assert "error" in result
        err = result["error"].lower()
        assert "not accessible" in err or "permission denied" in err
        set_current_user(None)


# ============================================================================
# delete_memory
# ============================================================================


class TestDeleteMemory:
    """Tests for the delete_memory MCP tool."""

    async def test_soft_delete(self, mcp_tools, auth_user, clean_test_data):
        """Test soft deleting a memory."""
        prefix = clean_test_data
        # Create a memory to delete
        created = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Memory to delete",
                "username": f"{prefix}user",
            },
        )
        memory_id = created["id"]

        result = await _call(
            mcp_tools,
            "delete_memory",
            {
                "memory_id": memory_id,
            },
        )

        assert result["success"] is True

        # Verify it's no longer retrievable
        get_result = await _call(
            mcp_tools,
            "get_memory",
            {
                "memory_id": memory_id,
            },
        )
        assert "error" in get_result

    async def test_soft_delete_flag_off_has_no_ldr_sidecar_write(
        self, mcp_tools, auth_user, db_pool, clean_test_data, monkeypatch
    ):
        """Flag OFF keeps delete behavior and emits no LDR observation rows."""
        monkeypatch.delenv("LUCENT_SHADOW_FORGET_ENABLED", raising=False)
        prefix = clean_test_data

        created = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Memory to delete no ldr row",
                "username": f"{prefix}user",
            },
        )
        memory_id = created["id"]

        result = await _call(mcp_tools, "delete_memory", {"memory_id": memory_id})
        assert result["success"] is True

        get_result = await _call(mcp_tools, "get_memory", {"memory_id": memory_id})
        assert "error" in get_result

        async with db_pool.acquire() as conn:
            count = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM memory_shadow_scores
                WHERE memory_id = $1
                  AND strategy = 'ldr-obs-v1'
                """,
                UUID(memory_id),
            )
        assert count == 0

    async def test_soft_delete_flag_on_writes_ldr_row_with_replacement_metadata(
        self, mcp_tools, auth_user, db_pool, clean_test_data, monkeypatch
    ):
        """Flag ON writes LDR observation row with edges-at-risk and canonical metadata."""
        monkeypatch.setenv("LUCENT_SHADOW_FORGET_ENABLED", "true")
        prefix = clean_test_data
        repo = MemoryRepository(db_pool)

        canonical = await repo.create(
            username=f"{prefix}user",
            type="technical",
            content=f"{prefix} canonical target",
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )
        source = await repo.create(
            username=f"{prefix}user",
            type="experience",
            content=f"{prefix} source to delete",
            metadata={"canonical_memory_id": str(canonical["id"])},
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )
        await repo.create(
            username=f"{prefix}user",
            type="experience",
            content=f"{prefix} inbound edge source",
            related_memory_ids=[source["id"]],
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )

        result = await _call(
            mcp_tools,
            "delete_memory",
            {"memory_id": str(source["id"])},
        )
        assert result["success"] is True

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT shadow_action, signals
                FROM memory_shadow_scores
                WHERE memory_id = $1
                  AND strategy = 'ldr-obs-v1'
                ORDER BY computed_at DESC
                LIMIT 1
                """,
                source["id"],
            )
        assert row is not None
        assert row["shadow_action"] == "would_demote"
        assert row["signals"]["would_demote_source_id"] == str(source["id"])
        assert row["signals"]["would_link_canonical_id"] == str(canonical["id"])
        assert row["signals"]["would_break_edges"] == 1
        assert row["signals"]["force_delete_compliance"] is False

    async def test_delete_nonexistent(self, mcp_tools, auth_user):
        """Test deleting a memory that doesn't exist."""
        result = await _call(
            mcp_tools,
            "delete_memory",
            {
                "memory_id": str(uuid4()),
            },
        )

        assert "error" in result

    async def test_delete_requires_auth(self, mcp_tools, test_memory):
        """Test that delete requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "delete_memory",
            {
                "memory_id": str(test_memory["id"]),
            },
        )

        assert "error" in result
        assert "Authentication" in result["error"] or "auth" in result["error"].lower()

    async def test_delete_individual_memory_rejected(
        self, mcp_tools, db_pool, auth_user, clean_test_data
    ):
        """Test that individual memories cannot be deleted via MCP."""
        prefix = clean_test_data
        # Create an individual memory directly in DB (bypassing MCP restriction)
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=f"{prefix}user",
            type="individual",
            content=f"{prefix} Individual memory",
            user_id=auth_user["id"],
            organization_id=auth_user["organization_id"],
        )

        result = await _call(
            mcp_tools,
            "delete_memory",
            {
                "memory_id": str(memory["id"]),
            },
        )

        assert "error" in result
        assert "Individual memories" in result["error"]

    async def test_delete_ownership_check(
        self, mcp_tools, db_pool, test_memory, test_organization, clean_test_data
    ):
        """Test that only the owner can delete a memory."""
        from lucent.db import UserRepository

        prefix = clean_test_data

        user_repo = UserRepository(db_pool)
        other_user = await user_repo.create(
            external_id=f"{prefix}other2",
            provider="local",
            organization_id=test_organization["id"],
            email=f"{prefix}other2@test.com",
            display_name=f"{prefix}Other User 2",
        )

        set_current_user(
            {
                "id": other_user["id"],
                "organization_id": other_user["organization_id"],
                "role": "member",
            }
        )

        result = await _call(
            mcp_tools,
            "delete_memory",
            {
                "memory_id": str(test_memory["id"]),
            },
        )

        assert "error" in result
        assert "not accessible" in result["error"].lower() or "Permission denied" in result["error"]
        set_current_user(None)


# ============================================================================
# get_existing_tags
# ============================================================================


class TestGetExistingTags:
    """Tests for the get_existing_tags MCP tool."""

    async def test_get_tags(self, mcp_tools, auth_user, clean_test_data):
        """Test retrieving existing tags with counts."""
        prefix = clean_test_data
        # Create memories with known tags
        for _ in range(3):
            await _call(
                mcp_tools,
                "create_memory",
                {
                    "type": "experience",
                    "content": f"{prefix} Tag count test",
                    "username": f"{prefix}user",
                    "tags": ["tag-count-test-abc"],
                },
            )

        result = await _call(mcp_tools, "get_existing_tags", {})

        assert "tags" in result
        assert "total_returned" in result
        # Find our test tag
        tag_entry = next((t for t in result["tags"] if t["tag"] == "tag-count-test-abc"), None)
        assert tag_entry is not None
        assert tag_entry["count"] >= 3

    async def test_get_tags_with_type_filter(self, mcp_tools, auth_user, clean_test_data):
        """Test getting tags filtered by memory type."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Tech tag test",
                "username": f"{prefix}user",
                "tags": ["tech-tag-filter-test"],
                "metadata": {"category": "tag-test"},
            },
        )

        result = await _call(
            mcp_tools,
            "get_existing_tags",
            {
                "type": "technical",
            },
        )

        assert "tags" in result
        tag_names = [t["tag"] for t in result["tags"]]
        assert "tech-tag-filter-test" in tag_names


# ============================================================================
# get_current_user_context
# ============================================================================


class TestGetCurrentUserContext:
    """Tests for the get_current_user_context MCP tool."""

    async def test_authenticated_user(self, mcp_tools, auth_user):
        """Test getting context for authenticated user."""
        result = await _call(mcp_tools, "get_current_user_context", {})

        assert "user" in result
        assert result["user"]["id"] == str(auth_user["id"])

    async def test_unauthenticated_user(self, mcp_tools):
        """Test getting context when not authenticated."""
        set_current_user(None)
        result = await _call(mcp_tools, "get_current_user_context", {})

        assert "error" in result
        assert "Not authenticated" in result["error"]


# ============================================================================
# get_tag_suggestions
# ============================================================================


class TestGetTagSuggestions:
    """Tests for the get_tag_suggestions MCP tool."""

    async def test_get_suggestions(self, mcp_tools, auth_user, clean_test_data):
        """Test getting tag suggestions for an existing tag prefix."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Tag suggestion test",
                "username": f"{prefix}user",
                "tags": ["suggestion-target-abc"],
            },
        )

        result = await _call(
            mcp_tools,
            "get_tag_suggestions",
            {
                "query": "suggestion-target",
            },
        )

        assert "suggestions" in result
        assert result["query"] == "suggestion-target"
        assert "total_returned" in result

    async def test_empty_query_rejected(self, mcp_tools, auth_user):
        """Test that empty query returns an error."""
        result = await _call(
            mcp_tools,
            "get_tag_suggestions",
            {
                "query": "   ",
            },
        )

        assert "error" in result
        assert "required" in result["error"].lower()

    async def test_limit_capped(self, mcp_tools, auth_user, clean_test_data):
        """Test that limit is capped at 25."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Limit cap test",
                "username": f"{prefix}user",
                "tags": ["limit-cap-tag"],
            },
        )

        result = await _call(
            mcp_tools,
            "get_tag_suggestions",
            {
                "query": "limit",
                "limit": 100,
            },
        )

        assert "suggestions" in result


# ============================================================================
# get_memory_versions
# ============================================================================


class TestGetMemoryVersions:
    """Tests for the get_memory_versions MCP tool."""

    async def test_get_versions_for_updated_memory(self, mcp_tools, auth_user, test_memory):
        """Test retrieving version history after an update."""
        memory_id = str(test_memory["id"])

        # Update to create version history
        await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": memory_id,
                "content": "Updated for version test",
            },
        )

        result = await _call(
            mcp_tools,
            "get_memory_versions",
            {
                "memory_id": memory_id,
            },
        )

        assert "versions" in result
        assert result["memory_id"] == memory_id
        assert "current_version" in result
        assert "total_count" in result
        assert "has_more" in result

    async def test_get_versions_nonexistent_memory(self, mcp_tools, auth_user):
        """Test getting versions for a nonexistent memory."""
        result = await _call(
            mcp_tools,
            "get_memory_versions",
            {
                "memory_id": str(uuid4()),
            },
        )

        assert "error" in result
        assert "not found" in result["error"].lower() or "not accessible" in result["error"].lower()

    async def test_get_versions_invalid_uuid(self, mcp_tools, auth_user):
        """Test getting versions with invalid UUID."""
        result = await _call(
            mcp_tools,
            "get_memory_versions",
            {
                "memory_id": "bad-uuid",
            },
        )

        assert "error" in result
        assert "Invalid" in result["error"]

    async def test_get_versions_requires_auth(self, mcp_tools, test_memory):
        """Test that getting versions requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "get_memory_versions",
            {
                "memory_id": str(test_memory["id"]),
            },
        )

        assert "error" in result
        assert "Authentication" in result["error"] or "auth" in result["error"].lower()


# ============================================================================
# restore_memory_version
# ============================================================================


class TestRestoreMemoryVersion:
    """Tests for the restore_memory_version MCP tool."""

    async def test_restore_requires_auth(self, mcp_tools, test_memory):
        """Test that restore requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "restore_memory_version",
            {
                "memory_id": str(test_memory["id"]),
                "version": 1,
            },
        )

        assert "error" in result
        assert "Authentication" in result["error"] or "auth" in result["error"].lower()

    async def test_restore_nonexistent_memory(self, mcp_tools, auth_user):
        """Test restoring a nonexistent memory."""
        result = await _call(
            mcp_tools,
            "restore_memory_version",
            {
                "memory_id": str(uuid4()),
                "version": 1,
            },
        )

        assert "error" in result

    async def test_restore_invalid_uuid(self, mcp_tools, auth_user):
        """Test restoring with invalid UUID format."""
        result = await _call(
            mcp_tools,
            "restore_memory_version",
            {
                "memory_id": "not-a-uuid",
                "version": 1,
            },
        )

        assert "error" in result
        assert "Invalid" in result["error"]

    async def test_restore_same_version_rejected(self, mcp_tools, auth_user, test_memory):
        """Test that restoring to the current version is rejected."""
        result = await _call(
            mcp_tools,
            "restore_memory_version",
            {
                "memory_id": str(test_memory["id"]),
                "version": test_memory["version"],
            },
        )

        assert "error" in result
        assert "already at version" in result["error"].lower()

    async def test_restore_to_previous_version(self, mcp_tools, auth_user, clean_test_data):
        """Test successfully restoring a memory to a previous version."""
        prefix = clean_test_data
        # Create via MCP so audit log/snapshot exists for version 1
        created = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Original content for restore test",
                "username": f"{prefix}user",
            },
        )
        memory_id = created["id"]
        original_content = created["content"]

        # Update the memory to create version 2
        await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": memory_id,
                "content": "Version 2 content",
            },
        )

        # Verify it was updated
        updated = await _call(mcp_tools, "get_memory", {"memory_id": memory_id})
        assert updated["content"] == "Version 2 content"
        assert updated["version"] == 2

        # Restore to version 1
        result = await _call(
            mcp_tools,
            "restore_memory_version",
            {
                "memory_id": memory_id,
                "version": 1,
            },
        )

        assert "error" not in result
        assert result["content"] == original_content
        assert result["version"] == 3  # restore creates a new version
        assert result["restored_from_version"] == 1


# ============================================================================
# create_daemon_task
# ============================================================================


class TestCreateDaemonTask:
    """Tests for the create_daemon_task MCP tool."""

    async def test_create_basic_task(self, mcp_tools, auth_user, clean_test_data):
        """Test creating a basic daemon task."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": f"{prefix} Review the auth module",
            },
        )

        assert "id" in result
        assert "daemon-task" in result["tags"]
        assert "pending" in result["tags"]
        assert "code" in result["tags"]  # default agent_type

    async def test_create_task_with_options(self, mcp_tools, auth_user, clean_test_data):
        """Test creating a daemon task with custom options."""
        prefix = clean_test_data
        result = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": f"{prefix} Research API patterns",
                "agent_type": "research",
                "context": "Focus on REST best practices",
                "tags": ["api"],
            },
        )

        assert "id" in result
        assert "research" in result["tags"]
        assert "api" in result["tags"]
        assert result["importance"] == 5

    async def test_create_task_invalid_agent_type(self, mcp_tools, auth_user):
        """Test that invalid agent_type returns an error."""
        result = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": "Should fail",
                "agent_type": "invalid",
            },
        )

        assert "error" in result
        assert "agent_type" in result["error"].lower()

    async def test_create_task_requires_auth(self, mcp_tools):
        """Test that task creation requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": "No auth task",
            },
        )

        assert "error" in result
        assert "Authentication" in result["error"] or "auth" in result["error"].lower()


# ============================================================================
# claim_task
# ============================================================================


class TestClaimTask:
    """Tests for the claim_task MCP tool."""

    async def test_claim_pending_task(self, mcp_tools, auth_user, clean_test_data):
        """Test claiming a pending daemon task."""
        prefix = clean_test_data
        task = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": f"{prefix} Task to claim",
            },
        )

        result = await _call(
            mcp_tools,
            "claim_task",
            {
                "memory_id": task["id"],
                "instance_id": "test-instance-1",
            },
        )

        assert "id" in result
        assert "claimed-by-test-instance-1" in result["tags"]
        assert "pending" not in result["tags"]

    async def test_claim_already_claimed(self, mcp_tools, auth_user, clean_test_data):
        """Test claiming a task that is already claimed."""
        prefix = clean_test_data
        task = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": f"{prefix} Task double claim",
            },
        )

        # First claim succeeds
        await _call(
            mcp_tools,
            "claim_task",
            {
                "memory_id": task["id"],
                "instance_id": "instance-a",
            },
        )

        # Second claim fails
        result = await _call(
            mcp_tools,
            "claim_task",
            {
                "memory_id": task["id"],
                "instance_id": "instance-b",
            },
        )

        assert "error" in result

    async def test_claim_invalid_uuid(self, mcp_tools, auth_user):
        """Test claiming with invalid UUID."""
        result = await _call(
            mcp_tools,
            "claim_task",
            {
                "memory_id": "not-a-uuid",
                "instance_id": "test-instance",
            },
        )

        assert "error" in result

    async def test_claim_requires_auth(self, mcp_tools):
        """Test that claiming requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "claim_task",
            {
                "memory_id": str(uuid4()),
                "instance_id": "test-instance",
            },
        )

        assert "error" in result


# ============================================================================
# release_claim
# ============================================================================


class TestReleaseClaim:
    """Tests for the release_claim MCP tool."""

    async def test_release_claimed_task(self, mcp_tools, auth_user, clean_test_data):
        """Test releasing a claimed task back to pending."""
        prefix = clean_test_data
        task = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": f"{prefix} Task to release",
            },
        )

        await _call(
            mcp_tools,
            "claim_task",
            {
                "memory_id": task["id"],
                "instance_id": "release-instance",
            },
        )

        result = await _call(
            mcp_tools,
            "release_claim",
            {
                "memory_id": task["id"],
                "instance_id": "release-instance",
            },
        )

        assert "id" in result
        assert "pending" in result["tags"]

    async def test_release_unclaimed_task(self, mcp_tools, auth_user, clean_test_data):
        """Test releasing a task that is not claimed."""
        prefix = clean_test_data
        task = await _call(
            mcp_tools,
            "create_daemon_task",
            {
                "description": f"{prefix} Not claimed task",
            },
        )

        result = await _call(
            mcp_tools,
            "release_claim",
            {
                "memory_id": task["id"],
            },
        )

        assert "error" in result

    async def test_release_requires_auth(self, mcp_tools):
        """Test that releasing requires authentication."""
        set_current_user(None)
        result = await _call(
            mcp_tools,
            "release_claim",
            {
                "memory_id": str(uuid4()),
            },
        )

        assert "error" in result


# ============================================================================
# export_memories
# ============================================================================


class TestExportMemories:
    """Tests for the export_memories MCP tool."""

    async def test_export_all(self, mcp_tools, auth_user, clean_test_data):
        """Test exporting all memories."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Export test memory",
                "username": f"{prefix}user",
                "tags": ["export-test"],
            },
        )

        result = await _call(mcp_tools, "export_memories", {})

        assert "metadata" in result
        assert "memories" in result
        assert result["metadata"]["total_count"] >= 1
        assert result["metadata"]["format"] == "json"
        assert "exported_at" in result["metadata"]

    async def test_export_with_type_filter(self, mcp_tools, auth_user, clean_test_data):
        """Test exporting with type filter."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Technical export test",
                "username": f"{prefix}user",
            },
        )

        result = await _call(
            mcp_tools,
            "export_memories",
            {
                "type": "technical",
            },
        )

        assert "memories" in result
        for mem in result["memories"]:
            assert mem["type"] == "technical"
        assert result["metadata"]["filters"].get("type") == "technical"

    async def test_export_with_tag_filter(self, mcp_tools, auth_user, clean_test_data):
        """Test exporting with tag filter."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} Tag export test",
                "username": f"{prefix}user",
                "tags": ["unique-export-tag-xyz"],
            },
        )

        result = await _call(
            mcp_tools,
            "export_memories",
            {
                "tags": ["unique-export-tag-xyz"],
            },
        )

        assert result["metadata"]["total_count"] >= 1

    async def test_export_with_importance_filter(self, mcp_tools, auth_user, clean_test_data):
        """Test exporting with importance range filter."""
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} High importance export",
                "username": f"{prefix}user",
                "importance": 9,
                "tags": ["importance-export-test"],
            },
        )

        result = await _call(
            mcp_tools,
            "export_memories",
            {
                "importance_min": 8,
                "importance_max": 10,
            },
        )

        assert "memories" in result
        for mem in result["memories"]:
            assert mem["importance"] >= 8

    async def test_export_repo_acl_filters_repo_tagged_results(
        self, mcp_tools, auth_user, clean_test_data, monkeypatch
    ):
        prefix = clean_test_data
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Private repo export",
                "username": f"{prefix}user",
                "metadata": {"repo": "org/private-repo"},
                "tags": ["acl-export", "private"],
            },
        )
        await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": f"{prefix} Untagged export",
                "username": f"{prefix}user",
                "tags": ["acl-export", "visible"],
                "metadata": {"category": "export-test"},
            },
        )

        async def _deny_access(self, user_id, repo_full_name):  # pragma: no cover - signature shim
            return False

        monkeypatch.setattr(
            "lucent.integrations.github_repo_access_service.GitHubRepoAccessService.check_access",
            _deny_access,
        )

        result = await _call(
            mcp_tools,
            "export_memories",
            {"tags": ["acl-export"]},
        )

        contents = {m["content"] for m in result["memories"]}
        assert f"{prefix} Private repo export" not in contents
        assert f"{prefix} Untagged export" in contents


# ============================================================================
# import_memories
# ============================================================================


class TestImportMemories:
    """Tests for the import_memories MCP tool."""

    async def test_import_from_list(self, mcp_tools, auth_user, clean_test_data):
        """Test importing from a JSON list of memories."""
        import json as _json

        prefix = clean_test_data
        memories_data = [
            {
                "type": "experience",
                "content": f"{prefix} Imported memory 1",
                "tags": ["import-test"],
                "importance": 5,
            },
            {
                "type": "technical",
                "content": f"{prefix} Imported memory 2",
                "tags": ["import-test"],
                "importance": 6,
            },
        ]

        result = await _call(
            mcp_tools,
            "import_memories",
            {
                "memories_json": _json.dumps(memories_data),
            },
        )

        assert "imported" in result or "total" in result

    async def test_import_from_export_object(self, mcp_tools, auth_user, clean_test_data):
        """Test importing from an export-format object with 'memories' key."""
        import json as _json

        prefix = clean_test_data
        export_data = {
            "metadata": {"format": "json"},
            "memories": [
                {
                    "type": "experience",
                    "content": f"{prefix} Export-format import",
                    "tags": ["import-export-test"],
                    "importance": 5,
                },
            ],
        }

        result = await _call(
            mcp_tools,
            "import_memories",
            {
                "memories_json": _json.dumps(export_data),
            },
        )

        assert "error" not in result

    async def test_import_invalid_json(self, mcp_tools, auth_user):
        """Test importing invalid JSON."""
        result = await _call(
            mcp_tools,
            "import_memories",
            {
                "memories_json": "not valid json{{{",
            },
        )

        assert "error" in result
        assert "JSON" in result["error"]

    async def test_import_invalid_structure(self, mcp_tools, auth_user):
        """Test importing with invalid structure (not a list or export object)."""
        import json as _json

        result = await _call(
            mcp_tools,
            "import_memories",
            {
                "memories_json": _json.dumps({"wrong": "structure"}),
            },
        )

        assert "error" in result


# ============================================================================
# get_memory_stats
# ============================================================================


class TestLifecycleToolsNotExposed:
    """Lifecycle/stat maintenance routines must not be registered as MCP tools."""

    def test_lifecycle_tools_are_not_public_mcp_tools(self, mcp_tools):
        registered = set(mcp_tools._tool_manager._tools)
        assert "get_memory_stats" not in registered
        assert "compute_vitality_scores" not in registered
        assert "compute_shadow_forget_scores" not in registered
        assert "get_shadow_forget_comparison" not in registered

# ============================================================================
# Team-mode fixtures and tests for share_memory / unshare_memory
# ============================================================================


@pytest_asyncio.fixture
async def team_mcp_tools(db_pool):
    """A FastMCP instance carrying the share/unshare tools.

    Sharing tools are registered unconditionally now — capability is decided by
    ``Permission.MEMORY_SHARE``, not by the deployment mode — so this fixture no
    longer has to fake a team licence. It keeps its name because the tests below
    are about the sharing surface as a unit.
    """
    mcp = FastMCP("test-sharing")
    register_tools(mcp)
    yield mcp


class TestShareMemory:
    """Tests for the share_memory MCP tool."""

    async def test_share_memory_success(
        self, team_mcp_tools, db_pool, auth_user, clean_test_data
    ):
        """Test sharing a memory files the org read clearance."""
        prefix = clean_test_data
        created = await _call(
            team_mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} shareable memory",
                "username": f"{prefix}user",
                "tags": ["test"],
            },
        )
        assert "id" in created

        result = await _call(
            team_mcp_tools,
            "share_memory",
            {
                "memory_id": created["id"],
            },
        )

        assert "error" not in result
        assert "shared" not in result
        assert await MemoryRepository(db_pool).is_org_shared(
            UUID(created["id"]), auth_user["organization_id"]
        )

    async def test_share_memory_requires_auth(self, team_mcp_tools, test_memory):
        """Test that share_memory requires authentication."""
        set_current_user(None)
        result = await _call(
            team_mcp_tools,
            "share_memory",
            {
                "memory_id": str(test_memory["id"]),
            },
        )
        assert "error" in result
        assert "Authentication required" in result["error"]

    async def test_share_memory_nonexistent(self, team_mcp_tools, auth_user):
        """Test sharing a nonexistent memory returns error."""
        result = await _call(
            team_mcp_tools,
            "share_memory",
            {
                "memory_id": str(uuid4()),
            },
        )
        assert "error" in result
        assert "not found" in result["error"].lower() or "not the owner" in result["error"].lower()

    async def test_share_memory_invalid_uuid(self, team_mcp_tools, auth_user):
        """Test sharing with invalid UUID returns error."""
        result = await _call(
            team_mcp_tools,
            "share_memory",
            {
                "memory_id": "not-a-uuid",
            },
        )
        assert "error" in result


class TestUnshareMemory:
    """Tests for the unshare_memory MCP tool (team mode only)."""

    async def test_unshare_memory_success(
        self, team_mcp_tools, db_pool, auth_user, clean_test_data
    ):
        """Test unsharing a shared memory removes the org read clearance."""
        prefix = clean_test_data
        created = await _call(
            team_mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": f"{prefix} unshareable memory",
                "username": f"{prefix}user",
                "tags": ["test"],
            },
        )

        # Share first
        await _call(
            team_mcp_tools,
            "share_memory",
            {
                "memory_id": created["id"],
            },
        )

        # Then unshare
        result = await _call(
            team_mcp_tools,
            "unshare_memory",
            {
                "memory_id": created["id"],
            },
        )

        assert "error" not in result
        assert "shared" not in result
        assert not await MemoryRepository(db_pool).is_org_shared(
            UUID(created["id"]), auth_user["organization_id"]
        )

    async def test_unshare_memory_requires_auth(self, team_mcp_tools, test_memory):
        """Test that unshare_memory requires authentication."""
        set_current_user(None)
        result = await _call(
            team_mcp_tools,
            "unshare_memory",
            {
                "memory_id": str(test_memory["id"]),
            },
        )
        assert "error" in result
        assert "Authentication required" in result["error"]

    async def test_unshare_memory_nonexistent(self, team_mcp_tools, auth_user):
        """Test unsharing a nonexistent memory returns error."""
        result = await _call(
            team_mcp_tools,
            "unshare_memory",
            {
                "memory_id": str(uuid4()),
            },
        )
        assert "error" in result

    async def test_unshare_memory_invalid_uuid(self, team_mcp_tools, auth_user):
        """Test unsharing with invalid UUID returns error."""
        result = await _call(
            team_mcp_tools,
            "unshare_memory",
            {
                "memory_id": "not-a-uuid",
            },
        )
        assert "error" in result


# ============================================================================
# Tool-description contract (self-documenting rejections)
# ============================================================================


class TestToolDescriptionContract:
    """Model-facing descriptions must state the contracts callers get wrong.

    A caller only sees these descriptions, so each assertion below pins a rule
    that a rejection otherwise has to teach the hard way. These tests render
    the tools and need no database.
    """

    @staticmethod
    def _descriptions():
        mcp = FastMCP("test-descriptions")
        register_tools(mcp)
        return {
            name: tool.description or ""
            for name, tool in mcp._tool_manager._tools.items()
        }

    def test_create_memory_documents_anchors_and_limits(self):
        description = self._descriptions()["create_memory"]

        assert "Technical anchor requirement" in description
        for field in (
            "category",
            "repo",
            "directory",
            "filename",
            "language",
            "code_snippet",
            "version_info",
        ):
            assert field in description
        assert "12,000 characters" in description
        assert "40,000 characters absolute" in description
        assert "store_user_file" in description
        assert "id/path" in description

    def test_update_memory_documents_wholesale_replacement(self):
        description = self._descriptions()["update_memory"]

        assert "REPLACED WHOLESALE" in description
        assert "ContentShrinkError" in description
        assert "append-first" in description
        assert "intentional rewrite" in description
        assert "expected_version" in description

    def test_update_memory_documents_anchor_enforcement(self):
        description = self._descriptions()["update_memory"]

        for field in (
            "category",
            "repo",
            "directory",
            "filename",
            "language",
            "code_snippet",
            "version_info",
        ):
            assert field in description
        assert "enforced against the" in description
        assert "12,000" in description
        assert "40,000" in description
        assert "store_user_file" in description

    def test_get_memory_documents_distinct_failure_modes(self):
        description = self._descriptions()["get_memory"]

        assert "the id never existed" in description
        assert "soft-deleted" in description
        assert "outside your scope" in description
        assert "exactly as received" in description


class TestMemoryContentLimitAtToolBoundary:
    """The 40,000-char content cap is enforced on the MCP write surface."""

    async def test_create_accepts_exactly_the_limit(self, mcp_tools, auth_user):
        content = "x" * MAX_MEMORY_CONTENT_CHARS

        result = await _call(
            mcp_tools, "create_memory", {"type": "experience", "content": content}
        )

        assert "error" not in result
        assert result["content"] == content
        assert len(result["content"]) == MAX_MEMORY_CONTENT_CHARS

    async def test_create_rejects_one_over_with_actionable_error(
        self, mcp_tools, auth_user
    ):
        content = "x" * (MAX_MEMORY_CONTENT_CHARS + 1)

        result = await _call(
            mcp_tools, "create_memory", {"type": "experience", "content": content}
        )

        assert "error" in result
        message = result["error"]
        assert f"{len(content):,}" in message
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message
        assert "store_user_file" in message
        assert "read_user_file" in message
        assert "id/path" in message

    async def test_update_accepts_exactly_the_limit(
        self, mcp_tools, auth_user, test_memory
    ):
        content = "x" * MAX_MEMORY_CONTENT_CHARS

        result = await _call(
            mcp_tools,
            "update_memory",
            {"memory_id": str(test_memory["id"]), "content": content},
        )

        assert "error" not in result
        assert result["content"] == content
        assert len(result["content"]) == MAX_MEMORY_CONTENT_CHARS

        fetched = await _call(
            mcp_tools, "get_memory", {"memory_id": str(test_memory["id"])}
        )
        assert fetched["content"] == content

    async def test_update_rejects_one_over_and_leaves_content_unchanged(
        self, mcp_tools, auth_user, test_memory
    ):
        original = test_memory["content"]

        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "x" * (MAX_MEMORY_CONTENT_CHARS + 1),
            },
        )

        assert "error" in result
        message = result["error"]
        assert f"{MAX_MEMORY_CONTENT_CHARS + 1:,}" in message
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message
        assert "store_user_file" in message

        fetched = await _call(
            mcp_tools, "get_memory", {"memory_id": str(test_memory["id"])}
        )
        assert fetched["content"] == original

    async def test_technical_at_20k_rejected_under_the_40k_ceiling(
        self, mcp_tools, auth_user
    ):
        content = "x" * 20_000

        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": content,
                "metadata": {"category": "content-limit-test"},
            },
        )

        assert "error" in result
        message = result["error"]
        assert f"{len(content):,}" in message  # 20,000
        assert f"{TECHNICAL_MEMORY_MAX_CONTENT_CHARS:,}" in message  # 12,000
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message  # 40,000 ceiling noted
        assert "store_user_file" in message

    async def test_technical_at_exactly_12k_accepted(self, mcp_tools, auth_user):
        content = "x" * TECHNICAL_MEMORY_MAX_CONTENT_CHARS

        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "technical",
                "content": content,
                "metadata": {"category": "content-limit-test"},
            },
        )

        assert "error" not in result
        assert len(result["content"]) == TECHNICAL_MEMORY_MAX_CONTENT_CHARS

    async def test_metadata_is_exempt_from_the_content_cap(
        self, mcp_tools, auth_user
    ):
        big_metadata = {"context": "m" * (MAX_MEMORY_CONTENT_CHARS + 10_000)}

        result = await _call(
            mcp_tools,
            "create_memory",
            {
                "type": "experience",
                "content": "small content with large metadata",
                "metadata": big_metadata,
            },
        )

        assert "error" not in result
        assert result["metadata"]["context"] == big_metadata["context"]

    async def test_tool_create_delegates_to_the_repository_choke_point(
        self, mcp_tools, auth_user, monkeypatch
    ):
        """Prove the tool shares the repo's enforcement instead of its own."""
        calls: list[str] = []
        original = MemoryRepository.create

        async def _spy(self, *args, **kwargs):
            calls.append(kwargs.get("content"))
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(MemoryRepository, "create", _spy)

        result = await _call(
            mcp_tools,
            "create_memory",
            {"type": "experience", "content": "choke-point delegation probe"},
        )

        assert "error" not in result
        assert calls == ["choke-point delegation probe"]

    async def test_tool_update_delegates_to_the_repository_choke_point(
        self, mcp_tools, auth_user, test_memory, monkeypatch
    ):
        calls: list[str] = []
        original = MemoryRepository.update

        async def _spy(self, *args, **kwargs):
            calls.append(kwargs.get("content"))
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(MemoryRepository, "update", _spy)

        result = await _call(
            mcp_tools,
            "update_memory",
            {
                "memory_id": str(test_memory["id"]),
                "content": "choke-point update probe",
            },
        )

        assert "error" not in result
        assert calls == ["choke-point update probe"]

