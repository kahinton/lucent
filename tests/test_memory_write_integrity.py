"""Memory write/read integrity regression tests.

Covers the platform-fix signatures from the studio-notebook 0503c568
incident (Phase 1 diagnosis, dedupe key ``notebook-0503c568-diagnosis``):

1. a written/updated memory stores and returns exactly the caller's content
2. an unguarded content update cannot silently discard prior content
3. a read returns exactly the stored bytes
"""

import pytest

from lucent.db import ContentShrinkError, MemoryRepository
from lucent.db.memory import (
    SYSTEM_MEMORY_AUTHOR,
    _coerce_memory_username,
    resolve_memory_username,
)
from lucent.models.validation import (
    MAX_MEMORY_CONTENT_CHARS,
    TECHNICAL_MEMORY_MAX_CONTENT_CHARS,
    MemoryContentTooLargeError,
)


def _long_content(prefix: str) -> str:
    return f"{prefix} header ✓\n" + ("- durable line\n" * 45) + "tail ✓"


async def _create(repo, test_user, prefix, content):
    return await repo.create(
        username=f"{prefix}user",
        type="experience",
        content=content,
        tags=["integrity"],
        user_id=test_user["id"],
        organization_id=test_user["organization_id"],
    )


class TestMemoryWriteReadByteFaithfulness:
    """Stored bytes and returned bytes must equal the caller's input exactly."""

    async def test_update_stores_and_returns_exact_content(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        original = _long_content(prefix)
        memory = await _create(repo, test_user, prefix, original)

        new_content = original + '\nappended: unicode ✓ "quoted" <tag>'
        result = await repo.update(
            memory_id=memory["id"],
            content=new_content,
            organization_id=test_user["organization_id"],
        )

        assert result is not None
        assert result["content"] == new_content
        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"] == new_content
        assert stored["content"].encode("utf-8") == new_content.encode("utf-8")

    async def test_read_returns_stored_bytes(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        content = _long_content(prefix) + "\nread-path tail ✓"
        memory = await _create(repo, test_user, prefix, content)

        fetched = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        async with db_pool.acquire() as conn:
            stored = await conn.fetchval(
                "SELECT content FROM memories WHERE id = $1", str(memory["id"])
            )

        assert fetched["content"] == stored == content


class TestConcurrentUpdateCannotDropContent:
    """An unguarded stale rewrite must fail instead of dropping content."""

    async def test_unguarded_shrink_is_rejected_and_content_intact(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        base = _long_content(prefix)
        memory = await _create(repo, test_user, prefix, base)

        appended = base + "\nwriter A appended"
        result = await repo.update(
            memory_id=memory["id"],
            content=appended,
            organization_id=test_user["organization_id"],
        )
        assert result["content"] == appended

        # A stale writer holding only a short excerpt tries to replace the
        # memory. Without expected_version this must fail loudly.
        with pytest.raises(ContentShrinkError):
            await repo.update(
                memory_id=memory["id"],
                content="tiny stale excerpt",
                organization_id=test_user["organization_id"],
            )

        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"] == appended
        assert "writer A appended" in stored["content"]

    async def test_unguarded_append_still_succeeds(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        base = _long_content(prefix)
        memory = await _create(repo, test_user, prefix, base)

        appended = base + "\nwriter B appended"
        result = await repo.update(
            memory_id=memory["id"],
            content=appended,
            organization_id=test_user["organization_id"],
        )

        assert result["content"] == appended
        assert result["content"].startswith(base)

    async def test_explicit_expected_version_allows_intentional_rewrite(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        base = _long_content(prefix)
        memory = await _create(repo, test_user, prefix, base)

        # An intentional, version-checked overwrite is still permitted.
        result = await repo.update(
            memory_id=memory["id"],
            content="deliberate replacement",
            expected_version=memory["version"],
            organization_id=test_user["organization_id"],
        )

        assert result["content"] == "deliberate replacement"


class TestMemoryContentCeiling:
    """The content cap is enforced in the repository, before any write."""

    async def test_create_over_ceiling_rejects_before_embedding_or_insert(
        self, db_pool, test_user, clean_test_data, monkeypatch
    ):
        import lucent.db.memory as memory_db

        async def _fail_if_embedded(_content):
            raise AssertionError("embedding must not run for an over-limit write")

        monkeypatch.setattr(memory_db, "_embedding_for_write", _fail_if_embedded)
        repo = MemoryRepository(db_pool)
        content = f"{clean_test_data} " + ("x" * MAX_MEMORY_CONTENT_CHARS)

        with pytest.raises(MemoryContentTooLargeError) as excinfo:
            await repo.create(
                username=None,
                type="experience",
                content=content,
                user_id=test_user["id"],
                organization_id=test_user["organization_id"],
            )

        message = str(excinfo.value)
        assert f"{len(content):,}" in message
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message
        assert "store_user_file" in message
        assert "id/path" in message

        async with db_pool.acquire() as conn:
            stored = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE content LIKE $1",
                f"{clean_test_data}%",
            )
        assert stored == 0

    async def test_technical_tier_stays_stricter_in_repository(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        content = f"{clean_test_data} " + ("x" * TECHNICAL_MEMORY_MAX_CONTENT_CHARS)

        with pytest.raises(MemoryContentTooLargeError) as excinfo:
            await repo.create(
                username=None,
                type="technical",
                content=content,
                metadata={"category": "test"},
                user_id=test_user["id"],
                organization_id=test_user["organization_id"],
            )

        assert f"{TECHNICAL_MEMORY_MAX_CONTENT_CHARS:,}" in str(excinfo.value)
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in str(excinfo.value)

    async def test_grandfathered_row_reads_intact_but_update_fails(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        memory = await repo.create(
            username=None,
            type="experience",
            content=f"{prefix} " + ("a" * 100),
            tags=["before"],
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        # Simulate a row written before the 40k ceiling existed.
        oversized = f"{prefix} " + ("b" * MAX_MEMORY_CONTENT_CHARS)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE memories SET content = $2 WHERE id = $1",
                str(memory["id"]),
                oversized,
            )

        # The read path is unaffected: full content comes back.
        fetched = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert fetched["content"] == oversized

        # Even a tags-only update fails with the same actionable error.
        with pytest.raises(MemoryContentTooLargeError) as excinfo:
            await repo.update(
                memory_id=memory["id"],
                tags=["after"],
                organization_id=test_user["organization_id"],
            )
        message = str(excinfo.value)
        assert f"{len(oversized):,}" in message
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message
        assert "store_user_file" in message

        # The row was neither rewritten nor truncated.
        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"] == oversized
        assert stored["tags"] == ["before"]


def _content_exactly(length: int, *, prefix: str = "") -> str:
    """Return a content string of exactly ``length`` characters."""
    assert len(prefix) <= length
    return prefix + ("x" * (length - len(prefix)))


async def _memory_row_snapshot(db_pool, memory_id) -> dict:
    """Capture every column an update could touch, including the vector."""
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT content, tags, importance, metadata, version, updated_at,
                      embedding::text AS embedding, embedding_model, embedded_at,
                      lifecycle_stage
               FROM memories WHERE id = $1""",
            str(memory_id),
        )
    assert row is not None
    return dict(row)


class TestMemoryContentLimitBoundaries:
    """The 40,000-char ceiling at its exact boundary (repository choke point)."""

    async def test_create_accepts_exactly_the_limit(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        content = _content_exactly(
            MAX_MEMORY_CONTENT_CHARS, prefix=f"{clean_test_data} "
        )
        assert len(content) == MAX_MEMORY_CONTENT_CHARS

        memory = await repo.create(
            username=None,
            type="experience",
            content=content,
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        assert memory["content"] == content
        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert len(stored["content"]) == MAX_MEMORY_CONTENT_CHARS
        assert stored["content"].encode("utf-8") == content.encode("utf-8")

    async def test_create_rejects_one_character_over_the_limit(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        content = _content_exactly(
            MAX_MEMORY_CONTENT_CHARS + 1, prefix=f"{clean_test_data} "
        )

        with pytest.raises(MemoryContentTooLargeError):
            await repo.create(
                username=None,
                type="experience",
                content=content,
                user_id=test_user["id"],
                organization_id=test_user["organization_id"],
            )

    async def test_update_accepts_exactly_the_limit(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=None,
            type="experience",
            content=f"{clean_test_data} small original",
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )
        content = _content_exactly(
            MAX_MEMORY_CONTENT_CHARS, prefix=f"{clean_test_data} "
        )

        result = await repo.update(
            memory_id=memory["id"],
            content=content,
            organization_id=test_user["organization_id"],
            user_id=test_user["id"],
        )

        assert result is not None
        assert result["content"] == content
        assert len(result["content"]) == MAX_MEMORY_CONTENT_CHARS
        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"].encode("utf-8") == content.encode("utf-8")

    async def test_update_rejects_one_character_over_the_limit(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        original = f"{clean_test_data} small original for update rejection"
        memory = await repo.create(
            username=None,
            type="experience",
            content=original,
            tags=["before"],
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )
        content = _content_exactly(
            MAX_MEMORY_CONTENT_CHARS + 1, prefix=f"{clean_test_data} "
        )

        with pytest.raises(MemoryContentTooLargeError):
            await repo.update(
                memory_id=memory["id"],
                content=content,
                organization_id=test_user["organization_id"],
                user_id=test_user["id"],
            )

        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"] == original
        assert stored["tags"] == ["before"]

    async def test_rejected_create_writes_nothing_and_skips_embedding(
        self, db_pool, test_user, clean_test_data, monkeypatch
    ):
        import lucent.db.memory as memory_db

        async def _fail_if_embedded(_content):
            raise AssertionError("embedding must not run for an over-limit create")

        monkeypatch.setattr(memory_db, "_embedding_for_write", _fail_if_embedded)
        repo = MemoryRepository(db_pool)
        org_id = test_user["organization_id"]

        async with db_pool.acquire() as conn:
            before = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE organization_id = $1",
                str(org_id),
            )

        with pytest.raises(MemoryContentTooLargeError):
            await repo.create(
                username=None,
                type="experience",
                content=_content_exactly(MAX_MEMORY_CONTENT_CHARS + 1),
                user_id=test_user["id"],
                organization_id=org_id,
            )

        async with db_pool.acquire() as conn:
            after = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE organization_id = $1",
                str(org_id),
            )
            marker = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE organization_id = $1 "
                "AND content LIKE $2",
                str(org_id),
                f"{clean_test_data}%",
            )
        assert after == before
        assert marker == 0

    async def test_rejected_update_leaves_row_untouched_and_skips_embedding(
        self, db_pool, test_user, clean_test_data, monkeypatch
    ):
        import lucent.db.memory as memory_db

        async def _fail_if_embedded(_content):
            raise AssertionError("embedding must not run for an over-limit update")

        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=None,
            type="experience",
            content=f"{clean_test_data} row to leave untouched",
            tags=["keep-me"],
            importance=4,
            metadata={"context": "original metadata"},
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )
        before = await _memory_row_snapshot(db_pool, memory["id"])

        # Only the rejected update must skip embedding; setup above may embed.
        monkeypatch.setattr(memory_db, "_embedding_for_write", _fail_if_embedded)

        with pytest.raises(MemoryContentTooLargeError):
            await repo.update(
                memory_id=memory["id"],
                content=_content_exactly(MAX_MEMORY_CONTENT_CHARS + 500),
                tags=["should-not-apply"],
                importance=9,
                metadata={"context": "should not apply either"},
                organization_id=test_user["organization_id"],
                user_id=test_user["id"],
            )

        # No content, tag, metadata, version, or embedding column moved.
        assert await _memory_row_snapshot(db_pool, memory["id"]) == before

    async def test_error_message_names_limit_actual_length_and_file_remedy(
        self, db_pool, test_user
    ):
        repo = MemoryRepository(db_pool)
        content = _content_exactly(MAX_MEMORY_CONTENT_CHARS + 777)

        with pytest.raises(MemoryContentTooLargeError) as excinfo:
            await repo.create(
                username=None,
                type="experience",
                content=content,
                user_id=test_user["id"],
                organization_id=test_user["organization_id"],
            )

        message = str(excinfo.value)
        # The limit, the actual length, and the actionable file-reference remedy.
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message  # 40,000
        assert f"{len(content):,}" in message  # 40,777
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}-character limit" in message
        assert "store_user_file" in message
        assert "read_user_file" in message
        assert "file" in message
        assert "id/path" in message

    async def test_technical_memory_at_20k_rejected_under_the_40k_ceiling(
        self, db_pool, test_user
    ):
        repo = MemoryRepository(db_pool)
        content = _content_exactly(20_000)

        with pytest.raises(MemoryContentTooLargeError) as excinfo:
            await repo.create(
                username=None,
                type="technical",
                content=content,
                metadata={"category": "content-limit-test"},
                user_id=test_user["id"],
                organization_id=test_user["organization_id"],
            )

        message = str(excinfo.value)
        assert f"{len(content):,}" in message  # 20,000
        assert f"{TECHNICAL_MEMORY_MAX_CONTENT_CHARS:,}" in message  # 12,000
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message  # 40,000 ceiling noted
        assert "store_user_file" in message

    async def test_technical_memory_at_exactly_12k_is_accepted(
        self, db_pool, test_user
    ):
        repo = MemoryRepository(db_pool)
        content = _content_exactly(TECHNICAL_MEMORY_MAX_CONTENT_CHARS)

        memory = await repo.create(
            username=None,
            type="technical",
            content=content,
            metadata={"category": "content-limit-test"},
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        assert len(memory["content"]) == TECHNICAL_MEMORY_MAX_CONTENT_CHARS

    async def test_grandfathered_over_limit_row_readable_searchable_uncorrupted(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        memory = await repo.create(
            username=None,
            type="experience",
            content=f"{prefix} grandfathered small original",
            tags=["before"],
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        # Simulate a row written directly in the DB before the ceiling existed,
        # bypassing the service that now enforces it.
        oversized = f"{prefix} grandfathered " + ("b" * (MAX_MEMORY_CONTENT_CHARS + 5_000))
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE memories SET content = $2, tags = $3 WHERE id = $1",
                str(memory["id"]),
                oversized,
                ["before", "grandfathered"],
            )

        # Readable: the read path does not enforce the write cap.
        fetched = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert fetched["content"] == oversized
        assert fetched["content"].encode("utf-8") == oversized.encode("utf-8")

        # Searchable: the over-limit row is still returned by search.
        result = await repo.search(
            query="grandfathered",
            memory_ids=[memory["id"]],
            requesting_user_id=test_user["id"],
            requesting_org_id=test_user["organization_id"],
            limit=10,
        )
        matches = [m for m in result["memories"] if m["id"] == memory["id"]]
        assert matches, "grandfathered over-limit memory must still appear in search"
        # Search truncates *display* content at TRUNCATE_LENGTH and flags it
        # (content_truncated); the stored row is the full, untruncated content.
        assert matches[0]["content_truncated"] is True
        assert matches[0]["content"] == (
            oversized[: MemoryRepository.TRUNCATE_LENGTH] + "..."
        )
        assert matches[0]["content"].startswith(f"{prefix} grandfathered ")
        after_search = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert after_search["content"] == oversized

        before = await _memory_row_snapshot(db_pool, memory["id"])
        with pytest.raises(MemoryContentTooLargeError) as excinfo:
            await repo.update(
                memory_id=memory["id"],
                tags=["after"],
                importance=9,
                organization_id=test_user["organization_id"],
                user_id=test_user["id"],
            )
        message = str(excinfo.value)
        assert f"{len(oversized):,}" in message
        assert f"{MAX_MEMORY_CONTENT_CHARS:,}" in message
        assert "store_user_file" in message

        # Neither corrupted nor truncated: every column is byte-for-byte intact.
        assert await _memory_row_snapshot(db_pool, memory["id"]) == before
        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"] == oversized

    async def test_metadata_is_not_subject_to_the_content_cap(
        self, db_pool, test_user
    ):
        repo = MemoryRepository(db_pool)
        small_content = "small content with large metadata"
        big_metadata = {"context": "m" * (MAX_MEMORY_CONTENT_CHARS + 10_000)}

        memory = await repo.create(
            username=None,
            type="experience",
            content=small_content,
            metadata=big_metadata,
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        assert memory["content"] == small_content
        assert memory["metadata"]["context"] == big_metadata["context"]
        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert len(stored["metadata"]["context"]) == len(big_metadata["context"])

    async def test_near_limit_round_trip_is_byte_faithful(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prefix = clean_test_data
        head = f"{prefix} unicode ✓ — "
        tail = " 🎯 tail"
        content = head + ("a" * (MAX_MEMORY_CONTENT_CHARS - 1 - len(head) - len(tail))) + tail
        assert len(content) == MAX_MEMORY_CONTENT_CHARS - 1

        memory = await repo.create(
            username=None,
            type="experience",
            content=content,
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["content"].encode("utf-8") == content.encode("utf-8")
        assert len(stored["content"]) == len(content)

        result = await repo.search(
            memory_ids=[memory["id"]],
            requesting_user_id=test_user["id"],
            requesting_org_id=test_user["organization_id"],
            limit=5,
        )
        matches = [m for m in result["memories"] if m["id"] == memory["id"]]
        assert matches, "near-limit memory must be returned by search"
        # Search truncates *display* content at TRUNCATE_LENGTH and flags it
        # rather than silently cutting; storage and get() keep every byte.
        assert matches[0]["content_truncated"] is True
        assert matches[0]["content"] == (
            content[: MemoryRepository.TRUNCATE_LENGTH] + "..."
        )
        after_search = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert after_search["content"].encode("utf-8") == content.encode("utf-8")
        assert len(after_search["content"]) == len(content)


class TestMemoryAttributionIsDerived:
    """memories.username is attribution, never caller-supplied text."""

    async def test_free_text_username_is_coerced_to_owner_identity(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        prose = (
            "Handoff: MCP \"Session not found\" — mechanism found, fix queued "
            "on your MacBook"
        )
        memory = await repo.create(
            username=prose,
            type="experience",
            content=f"{clean_test_data} attribution regression",
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )

        assert memory["username"] == test_user["display_name"]
        assert prose not in memory["username"]

        stored = await repo.get(
            memory["id"], organization_id=test_user["organization_id"]
        )
        assert stored["username"] == test_user["display_name"]

    async def test_omitted_username_is_derived_from_owner(
        self, db_pool, test_user, clean_test_data
    ):
        repo = MemoryRepository(db_pool)
        memory = await repo.create(
            username=None,
            type="experience",
            content=f"{clean_test_data} derived attribution",
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
        )
        assert memory["username"] == test_user["display_name"]

    async def test_resolver_uses_system_principal_without_owner(self, db_pool):
        assert await resolve_memory_username(db_pool, None) == SYSTEM_MEMORY_AUTHOR

    def test_registered_system_principal_is_preserved(self):
        assert _coerce_memory_username("Lucent Daemon", "resolved-user") == (
            "Lucent Daemon"
        )
        assert _coerce_memory_username("System", "resolved-user") == "System"

    def test_unregistered_username_is_never_returned(self):
        assert _coerce_memory_username("some chat prose", "resolved-user") == (
            "resolved-user"
        )
        assert _coerce_memory_username(None, "resolved-user") == "resolved-user"
