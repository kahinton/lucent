"""MCP tools for memory CRUD operations."""

import asyncio
import json
import os
from datetime import datetime
from typing import Any
from uuid import UUID

from mcp.server import MCPServer as FastMCP

from lucent.auth import get_current_api_key_id, get_current_user
from lucent.db import (
    AccessRepository,
    AuditRepository,
    ContentShrinkError,
    DuplicateTechnicalMemoryError,
    MemoryRepository,
    UserRepository,
    VersionConflictError,
    get_first_memory_owner,
    get_pool,
    init_db,
)
from lucent.integrations.github_repo_access_service import GitHubRepoAccessService
from lucent.logging import get_logger
from lucent.models.memory import (
    MAX_MEMORY_CONTENT_CHARS,
    CreateMemoryInput,
    MemoryType,
    SearchMemoriesInput,
    UpdateMemoryInput,
)
from lucent.models.validation import (
    MEMORY_CONTENT_LIMIT_REMEDY,
    TECHNICAL_MEMORY_ANCHOR_FIELDS,
    TECHNICAL_MEMORY_MAX_CONTENT_CHARS,
    MemoryContentTooLargeError,
    normalize_tags,
    validate_memory_content_quality,
    validate_memory_content_size,
    validate_metadata,
)
from lucent.security import scan_content_for_injection
from lucent.services.memory_access_service import MemoryAccessService
from lucent.tools.annotations import CREATE_ONLY, MUTATING, READ_ONLY

logger = get_logger("tools.memories")
CREATABLE_MEMORY_TYPES = {MemoryType.EXPERIENCE, MemoryType.TECHNICAL, MemoryType.GOAL}


def _error_response(message: str) -> str:
    """Create a consistent JSON error response for MCP tools.

    Args:
        message: The error message to include.

    Returns:
        JSON string with {"error": message} format.
    """
    return json.dumps({"error": message})


async def _get_current_user_id() -> UUID | None:
    """Get the current user ID from auth context."""
    current_user = get_current_user()
    if current_user:
        return current_user["id"]
    return None


async def _get_current_user_context() -> tuple[UUID | None, UUID | None, str | None, str | None, UUID | None]:
    """Get the current user ID, organization ID, role, and memory scope info.

    When memory_scope == 'user' and memory_scope_user_id is set, the returned
    user_id is the scoped user (not the API key owner), so all downstream
    memory operations are automatically restricted to that user.

    Returns:
        Tuple of (user_id, organization_id, role, memory_scope, memory_scope_user_id).
        Any may be None.
    """
    current_user = get_current_user()
    if current_user:
        memory_scope = current_user.get("memory_scope")
        raw_scope_uid = current_user.get("memory_scope_user_id")
        memory_scope_user_id = UUID(str(raw_scope_uid)) if raw_scope_uid else None

        # When scoped to a specific user, return that user's ID as the effective user_id
        effective_user_id = current_user["id"]
        if memory_scope == "user" and memory_scope_user_id is not None:
            effective_user_id = memory_scope_user_id

        return (
            effective_user_id,
            current_user.get("organization_id"),
            current_user.get("role", "member"),
            memory_scope,
            memory_scope_user_id,
        )
    return None, None, None, None, None


def _get_current_username() -> str | None:
    """Get the current user's display name or username.

    Returns:
        The user's display_name, email, username, or None if not authenticated.
    """
    current_user = get_current_user()
    if current_user:
        return (
            current_user.get("display_name")
            or current_user.get("email")
            or current_user.get("username")
            or str(current_user["id"])
        )
    return None


def _get_audit_context() -> dict[str, Any]:
    """Get the audit context including API key ID if authenticated via API key.

    Returns:
        Dict with auth_method and optional api_key_id.
    """
    api_key_id = get_current_api_key_id()
    if api_key_id:
        return {
            "auth_method": "api_key",
            "api_key_id": str(api_key_id),
        }
    return {"auth_method": "session"}


def _build_snapshot(memory: dict[str, Any]) -> dict[str, Any]:
    """Build a full snapshot of a memory's state for versioning.

    Captures all mutable fields so the memory can be restored to this exact state.

    Args:
        memory: The memory dict to snapshot.

    Returns:
        A JSON-serializable snapshot dict.
    """
    return {
        "content": memory["content"],
        "tags": memory["tags"],
        "importance": memory["importance"],
        "metadata": memory["metadata"],
        "related_memory_ids": [str(uid) for uid in memory.get("related_memory_ids", [])],
    }


def _extract_ldr_canonical_id(memory: dict[str, Any]) -> UUID | None:
    """Extract optional replacement-edge canonical ID for LDR observation."""
    metadata = memory.get("metadata")
    if not isinstance(metadata, dict):
        return None

    for key in ("canonical_memory_id", "canonical_id", "replacement_memory_id"):
        raw_value = metadata.get(key)
        if raw_value is None:
            continue
        try:
            return UUID(str(raw_value))
        except (TypeError, ValueError):
            logger.debug("Ignoring invalid LDR canonical id metadata key=%s", key)
            return None
    return None


async def _get_repository() -> MemoryRepository:
    """Get a memory repository, initializing the database if needed."""
    try:
        pool = await get_pool()
    except RuntimeError:
        # Pool not initialized yet, initialize it now
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL environment variable is required")
        pool = await init_db(database_url)
    return MemoryRepository(pool)


async def _get_audit_repository() -> AuditRepository:
    """Get an audit repository, initializing the database if needed."""
    try:
        pool = await get_pool()
    except RuntimeError:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL environment variable is required")
        pool = await init_db(database_url)
    return AuditRepository(pool)


async def _get_access_repository() -> AccessRepository:
    """Get an access repository, initializing the database if needed."""
    try:
        pool = await get_pool()
    except RuntimeError:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL environment variable is required")
        pool = await init_db(database_url)
    return AccessRepository(pool)


async def _safe_log_batch_access(
    *,
    memory_ids: list[UUID],
    access_type: str,
    user_id: UUID | None,
    organization_id: UUID | None,
    context: dict[str, Any] | None = None,
    log_label: str = "log_batch_access",
) -> None:
    """Best-effort access-log writer for fire-and-forget background use.

    The access log (`memory_access_log` + `memories.last_accessed_at` UPDATE)
    takes row-level write locks on the hot `memories` table. Awaiting it on
    the read response path (e.g. `search_memories`) lets a single concurrent
    writer (consolidation, vitality scoring, `update_memory`) pin the search
    response for tens of seconds and trip the upstream MCP 60s timeout
    (`-32001`). The log is already best-effort; this helper preserves that
    semantic while moving it off the request path.

    See `docs/investigations/2026-06-search-memories-tag-timeout.md` Fix 1.
    """
    try:
        access_repo = await _get_access_repository()
        await access_repo.log_batch_access(
            memory_ids=memory_ids,
            access_type=access_type,
            user_id=user_id,
            organization_id=organization_id,
            context=context,
        )
    except Exception:
        logger.debug("Background %s failed", log_label, exc_info=True)


async def _get_memory_access_service(user_role: str | None = None) -> MemoryAccessService:
    repo = await _get_repository()
    try:
        pool = await get_pool()
    except RuntimeError:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL environment variable is required")
        pool = await init_db(database_url)
    is_admin = (user_role or "").lower() in {"admin", "owner"}
    _, org_id, _, _, _ = await _get_current_user_context()
    return MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        organization_id=str(org_id) if org_id else None,
        is_admin=is_admin,
    )


def register_tools(mcp: FastMCP) -> None:
    """Register all memory tools with the MCP server."""

    # Build the docstring dynamically from the models
    # Note: Individual memories are excluded because they are auto-created when users join
    create_memory_description = """Create a new memory in the knowledge base.

Args:
    type: Type of memory - one of: experience, technical, goal.
    content: The main content/description of the memory.
    username: Optional username (defaults to authenticated user).
    tags: Optional list of tags for categorization.
    importance: Importance rating from 1 (routine) to 10 (essential). Default is 5.
    related_memory_ids: Optional list of UUIDs of related memories to link.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    metadata: Optional type-specific metadata. Structure depends on memory type:
        - experience: {context, outcome, lessons_learned[], related_entities[]}
        - technical: {category, language, code_snippet, references[], version_info, repo, directory, filename}
        - goal: {status, deadline,
          milestones[{description, status, completed_at}],
          blockers[], progress_notes[{date, note}], priority}
        - individual: {name, relationship, organization, role,
          contact_info{email, phone, linkedin, github, other},
          preferences[],
          interaction_history[{date, context, notes}],
          last_interaction}
    shared: Whether the memory is visible to other users in the same organization. Default is false.

Duplicate protection:
    Technical memories with metadata.repo and metadata.filename are unique across
    the caller's own memories plus shared org memories. If create_memory returns
    a duplicate error, do NOT retry creation. Read/update the existing memory ID
    and intelligently combine the new information with the existing content:
    preserve durable facts, merge non-overlapping details, reconcile conflicts,
    carry forward useful tags/references/metadata, and do not simply overwrite.

Technical memory quality rules:
    Technical memories are injected as future working context. They must be
    concise reference material about durable system/code/domain behavior, not
    task reports, milestone deliverables, research dumps, PR summaries, or
    changelog entries. Use type="experience" for task outcomes/research notes
    and persist full deliverables to the target repo/docs plus task outputs.
""" + f"""
Technical anchor requirement (enforced on create and update):
    Every technical memory must carry at least one non-empty anchor field in
    metadata: {", ".join(TECHNICAL_MEMORY_ANCHOR_FIELDS)}.
    update_memory applies the same rule to the resulting content and metadata,
    including the stored metadata when you omit the metadata argument — so a
    technical memory can never be created or changed without an anchor.

Length limits (enforced on create and update):
    Technical memories: {TECHNICAL_MEMORY_MAX_CONTENT_CHARS:,} characters.
    Any memory type: {MAX_MEMORY_CONTENT_CHARS:,} characters absolute.
    Do not trim real detail just to fit the cap — if the subject genuinely
    needs more room, it is too big for a memory. If your content is larger:
    {MEMORY_CONTENT_LIMIT_REMEDY}
    Keep one memory per distinct subject: split into focused memories rather
    than padding one large memory.

Returns:
    JSON string with the created memory including its ID.
"""

    @mcp.tool(description=create_memory_description, annotations=CREATE_ONLY)
    async def create_memory(
        type: str,
        content: str,
        username: str | None = None,
        tags: list[str] | None = None,
        importance: int = 5,
        related_memory_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        shared: bool = False,
    ) -> str:
        try:
            # Validate input
            memory_type = MemoryType(type)

            # Individual memories cannot be created via MCP
            # - they are auto-created when users are added
            if memory_type == MemoryType.INDIVIDUAL:
                return _error_response(
                    "Individual memories cannot be created directly."
                    " They are automatically created when users"
                    " are added to the system."
                )

            if memory_type not in CREATABLE_MEMORY_TYPES:
                return _error_response(
                    "Invalid memory type. Must be one of: experience, technical, goal"
                )

            try:
                validate_memory_content_size(memory_type, content)
            except MemoryContentTooLargeError as e:
                return _error_response(str(e))

            # Validate and normalize metadata for the memory type
            validated_metadata = validate_metadata(memory_type, metadata)

            # Get current user context (from auth context or dev mode)
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            current_user = get_current_user()
            _ext_id = (current_user or {}).get("external_id") or ""
            is_daemon_key_owner = bool(
                current_user
                and _ext_id.startswith("daemon-service:")
            )
            is_scoped_to_human = bool(
                memory_scope == "user"
                and memory_scope_user_id is not None
                and current_user
                and memory_scope_user_id != current_user["id"]
            )

            # Scoped daemon keys execute on a user's behalf. Attribute the
            # resulting memory to that effective user rather than the key owner.
            attribution_user = current_user
            if is_scoped_to_human:
                pool = await get_pool()
                attribution_user = await UserRepository(pool).get_by_id(memory_scope_user_id)

            auth_username = (
                attribution_user.get("display_name")
                or attribution_user.get("email")
                or attribution_user.get("username")
                or str(attribution_user["id"])
                if attribution_user
                else None
            )
            # Attribution comes from the authenticated principal only. The
            # tool's `username` argument is accepted for API compatibility but
            # is never an identity source (see MemoryRepository.create).
            effective_username = auth_username or "unknown"
            is_daemon = is_daemon_key_owner and not is_scoped_to_human

            if is_daemon:
                # Memories going forward are owned by a real user: an unscoped
                # daemon key attributes its writes to the org's first owner
                # (the daemon works for the owner). No org-wide force-share —
                # sharing is the owner's explicit choice.
                pool = await get_pool()
                first_owner = await get_first_memory_owner(pool, org_id)
                if first_owner is not None:
                    user_id = UUID(first_owner["id"])
                    attribution_user = {
                        "id": first_owner["id"],
                        "display_name": first_owner["display_name"],
                        "username": first_owner["display_name"],
                        "email": None,
                    }
                    effective_username = first_owner["display_name"]

            logger.info("create_memory: type=%s, user=%s, tags=%s", type, effective_username, tags)

            # Normalize tags: replace prohibited tags, auto-tag daemon content
            effective_tags = normalize_tags(tags, is_daemon=is_daemon)

            validate_memory_content_quality(
                memory_type,
                content,
                metadata=validated_metadata,
                tags=effective_tags,
            )

            # Scan content for prompt injection patterns (defense-in-depth)
            injection_matches = scan_content_for_injection(content)
            if injection_matches:
                logger.warning(
                    "Memory content flagged as suspicious: user=%s, patterns=%s",
                    effective_username,
                    injection_matches,
                )
                if effective_tags is None:
                    effective_tags = []
                if "suspicious_content" not in effective_tags:
                    effective_tags.append("suspicious_content")

            input_data = CreateMemoryInput(
                username=effective_username,
                type=memory_type,
                content=content,
                tags=effective_tags,
                importance=importance,
                related_memory_ids=[UUID(uid) for uid in (related_memory_ids or [])],
                metadata=validated_metadata,
            )

            # Type-based default sharing:
            # - technical: shared by default (org knowledge)
            # - experience: private by default (personal work log)
            # - goal: shared with Lucent (working contract), respects explicit shared param
            # - individual: always private (handled separately, can't be created via MCP)
            #
            # Daemon-created memories in scoped sessions inherit the scope's
            # sharing context (scoped key already restricts to correct user).
            # There is no daemon force-share: daemon-authored memories are
            # attributed to the org's first owner and share like any other
            # user's memory.
            if memory_type == MemoryType.TECHNICAL:
                # Shared by default unless caller explicitly sets shared=False
                effective_shared = shared if shared is not None else True
            elif memory_type == MemoryType.EXPERIENCE:
                # Private by default
                effective_shared = shared if shared else False
            else:
                # Goals and others: respect caller preference
                effective_shared = shared

            repo = await _get_repository()
            result = await repo.create(
                # Stored attribution is derived from user_id, not from text.
                username=None,
                type=input_data.type.value,
                content=input_data.content,
                tags=input_data.tags,
                importance=input_data.importance,
                related_memory_ids=input_data.related_memory_ids,
                metadata=input_data.metadata,
                user_id=user_id,
                organization_id=org_id,
                shared=effective_shared,
                daemon_reader_id=(
                    UUID(str(current_user["id"])) if is_daemon else None
                ),
            )

            # Log the creation in audit log with version snapshot
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=result["id"],
                action_type="create",
                user_id=user_id,
                organization_id=org_id,
                new_values={
                    "username": result["username"],
                    "type": input_data.type.value,
                    "content": input_data.content,
                    "tags": input_data.tags,
                    "importance": input_data.importance,
                    "metadata": input_data.metadata,
                },
                context=_get_audit_context(),
                version=1,
                snapshot=_build_snapshot(result),
            )

            return json.dumps(_serialize_memory(result), indent=2)

        except DuplicateTechnicalMemoryError as e:
            logger.info("create_memory duplicate technical file memory: %s", e.memory_id)
            return _error_response(e.message)
        except ValueError as e:
            logger.warning("create_memory validation error: %s", e)
            return _error_response(str(e))
        except Exception as e:
            logger.error("create_memory failed", exc_info=e)
            return _error_response(f"Failed to create memory: {e}")

    @mcp.tool(annotations=READ_ONLY)
    async def get_memory(memory_id: str) -> str:
        """Retrieve a memory by its ID.

        Returns the memory only if you own it or it's shared within your organization.

        For retrieving multiple memories at once, use get_memories instead.

        Args:
            memory_id: The UUID of the memory to retrieve.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string with the full memory details, or an error that
            distinguishes the three failure modes: the id never existed, the
            row was soft-deleted (the error carries the deletion timestamp), or
            the row exists but is outside your scope (another organization or
            no read clearance). The received id is echoed exactly as received,
            so a malformed id is visible in the error.
        """
        try:
            uuid_id = UUID(memory_id)

            logger.debug("get_memory: id=%s", memory_id)

            memory_access = await _get_memory_access_service()

            # Get current user context for access control
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            if user_id is not None and org_id is not None:
                # Use access-controlled get
                result = await memory_access.get_accessible(
                    uuid_id,
                    user_id,
                    org_id,
                    memory_scope=memory_scope,
                )
            else:
                # No auth context — deny access rather than falling back to unscoped query
                return _error_response(
                    "Authentication required: unable to determine user context for access control"
                )

            if result is None:
                # A None result has three materially different causes. The old
                # shared "not found or not accessible" message made them
                # indistinguishable, so callers retried ids that had been
                # soft-deleted seconds to hours earlier. Probe existence (never
                # content) and say which one happened.
                state = await memory_access.repo.get_memory_state(
                    uuid_id, organization_id=org_id, user_id=user_id
                )
                if state is None:
                    return _error_response(
                        f"Memory not found: no memory exists with id '{memory_id}'. "
                        "Check the id — it is echoed exactly as received — or find "
                        "the memory with search_memories."
                    )
                if state.get("same_organization") and state.get("deleted_at") is not None:
                    return _error_response(
                        f"Memory {memory_id} was soft-deleted at "
                        f"{state['deleted_at']} and is not retrievable. Create a "
                        "new memory with the information you need, or ask an admin "
                        "to recover it from a database backup."
                    )
                return _error_response(
                    f"Memory {memory_id} exists but is outside your scope: it "
                    "belongs to a different organization, or you hold no read "
                    "clearance for it. Ask the owner to share it with you, or an "
                    "admin to grant access."
                )

            if result.get("_access_denied"):
                repo_name = (result.get("metadata") or {}).get("repo")
                return _error_response(
                    f"Memory {memory_id} exists but your access to repository "
                    f"'{repo_name}' is denied. Request access to that repository, "
                    "or ask the owner to share the memory another way."
                )

            # Log the access
            try:
                access_repo = await _get_access_repository()
                await access_repo.log_access(
                    memory_id=uuid_id,
                    access_type="view",
                    user_id=user_id,
                    organization_id=org_id,
                )
            except Exception:
                logger.debug("Access log failed for get_memory", exc_info=True)

            return json.dumps(_serialize_memory(result), indent=2)

        except ValueError as e:
            return _error_response(
                f"Invalid memory id {memory_id!r}: not a valid UUID ({e}). Pass "
                "the id exactly as returned by create_memory or search_memories."
            )
        except Exception as e:
            logger.error("get_memory failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to retrieve memory: {e}")

    @mcp.tool(annotations=READ_ONLY)
    async def get_memories(memory_ids: list[str]) -> str:
        """Retrieve multiple memories by their IDs in a single call.

        Returns only memories you own or that are shared within your organization.
        More efficient than calling get_memory multiple times when you need
        several memories (e.g., after a search returns truncated results).

        Args:
            memory_ids: List of UUIDs of memories to retrieve.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string with:
            - memories: List of full memory details for accessible memories
            - not_found: List of IDs that were not found or not accessible
            - total_requested: Number of IDs requested
            - total_found: Number of memories successfully retrieved
        """
        try:
            if not memory_ids:
                return _error_response("memory_ids list cannot be empty")

            if len(memory_ids) > 100:
                return _error_response("Cannot request more than 100 memories at once")

            # Parse and validate all UUIDs first
            try:
                uuid_ids = [UUID(mid) for mid in memory_ids]
            except ValueError as e:
                return _error_response(f"Invalid memory ID format: {e}")

            memory_access = await _get_memory_access_service()

            # Get current user context for access control
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            memories = []
            not_found = []
            accessed_ids: list[UUID] = []

            for uuid_id, original_id in zip(uuid_ids, memory_ids):
                if user_id is not None and org_id is not None:
                    result = await memory_access.get_accessible(
                        uuid_id,
                        user_id,
                        org_id,
                        memory_scope=memory_scope,
                    )
                else:
                    # No auth context — deny access rather than falling back to unscoped query
                    return _error_response(
                        "Authentication required: unable to determine "
                        "user context for access control"
                    )

                if result is None:
                    not_found.append(original_id)
                else:
                    memories.append(_serialize_memory(result))
                    accessed_ids.append(uuid_id)

            # Log access in a single batch — fire-and-forget so the response
            # is not held by row-level write locks taken by the access log.
            # See docs/investigations/2026-06-search-memories-tag-timeout.md.
            if accessed_ids:
                asyncio.create_task(
                    _safe_log_batch_access(
                        memory_ids=accessed_ids,
                        access_type="view",
                        user_id=user_id,
                        organization_id=org_id,
                        log_label="get_memories access log",
                    )
                )

            return json.dumps(
                {
                    "memories": memories,
                    "not_found": not_found,
                    "total_requested": len(memory_ids),
                    "total_found": len(memories),
                },
                indent=2,
            )

        except Exception as e:
            logger.error("get_memories failed", exc_info=e)
            return _error_response(f"Failed to retrieve memories: {str(e)}")

    @mcp.tool(annotations=READ_ONLY)
    async def get_current_user_context() -> str:
        """Get the current authenticated user's context and their individual memory.

        This is the recommended way to start a conversation - call this first to get:
        - Who you're talking to (name, email, role)
        - Their individual memory with preferences, working style, and history
        - Recent project context they've been working on

        Returns:
            JSON string with:
            - user: Basic user info (id, name, email, role)
            - individual_memory: Their full individual memory if it exists
            - error: Error message if not authenticated
        """
        try:
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            if user_id is None:
                return _error_response("Not authenticated")

            current_user = get_current_user()

            # Build user info
            user_info = {
                "id": str(user_id),
                "organization_id": str(org_id) if org_id else None,
                "role": user_role,
            }

            if current_user:
                user_info["display_name"] = current_user.get("display_name")
                user_info["email"] = current_user.get("email")

            # Get their individual memory
            repo = await _get_repository()
            individual_memory = await repo.get_individual_memory_for_user(
                user_id, organization_id=org_id
            )

            result = {
                "user": user_info,
                "individual_memory": _serialize_memory(individual_memory)
                if individual_memory
                else None,
            }

            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error("get_current_user_context failed", exc_info=e)
            return _error_response(f"Failed to get user context: {str(e)}")

    @mcp.tool(annotations=READ_ONLY)
    async def search_memories(
        query: str | None = None,
        username: str | None = None,
        type: str | None = None,
        tags: list[str] | None = None,
        importance_min: int | None = None,
        importance_max: int | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        memory_ids: list[str] | None = None,
        offset: int = 0,
        limit: int = 5,
        include_archived: bool = False,
    ) -> str:
        """Search memories by hybrid relevance with optional filters.

        Queries are ranked across content, tags, and metadata using full-text,
        exact-phrase, and fuzzy word matching.

        Args:
            query: Optional natural-language search query.
            username: Optional filter to only return memories for a specific user.
            type: Optional filter by memory type
                (experience, technical, goal, individual).
            tags: Optional list of tags to filter by
                (memories may match any specified tag).
            importance_min: Optional minimum importance rating (1-10).
            importance_max: Optional maximum importance rating (1-10).
            created_after: Optional ISO datetime string to filter memories created after this date.
            created_before: Optional ISO datetime string to filter
                memories created before this date.
            memory_ids: Optional list of specific memory UUIDs to retrieve.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
            offset: Pagination offset (default 0).
            limit: Maximum number of results to return (default 5, max 50).
            include_archived: When False (default), memories with
                ``lifecycle_stage`` in ``('archived', 'forgotten')`` are
                excluded — but only when the
                ``LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED`` rollout flag is on.
                When True, archived/forgotten memories are returned alongside
                active ones (each result already exposes ``lifecycle_stage``).

        Returns:
            JSON string with search results including:
            - memories: List of matching memories (content truncated to 1000 chars)
            - total_count: Total number of matching memories
            - offset: Current pagination offset
            - limit: Results per page
            - has_more: Whether more results are available
            - match_quality: ONLY on an empty text search. Explains WHY nothing
              came back so a zero is never mistaken for proof a memory does not
              exist. Carries ``reason``, a human-readable ``hint`` (also mirrored
              as ``notice``), the stemmed ``query_terms``,
              ``terms_required_together``, ``memories_matching_filters``,
              ``memories_matching_any_term`` and ``best_term_overlap``. Key
              reasons: ``no_memory_contains_any_query_term`` and
              ``query_vocabulary_not_in_corpus`` mean a genuine no-match, while
              ``terms_too_scattered`` means memories DID match but were cut for
              match quality — retry with fewer, more specific keywords.
        """
        try:
            # Parse and validate input
            memory_type = MemoryType(type) if type else None
            parsed_created_after = datetime.fromisoformat(created_after) if created_after else None
            parsed_created_before = (
                datetime.fromisoformat(created_before) if created_before else None
            )
            parsed_memory_ids = [UUID(uid) for uid in memory_ids] if memory_ids else None

            logger.info("search_memories: query=%s, type=%s, tags=%s", query, type, tags)

            search_input = SearchMemoriesInput(
                query=query,
                username=username,
                type=memory_type,
                tags=tags,
                importance_min=importance_min,
                importance_max=importance_max,
                created_after=parsed_created_after,
                created_before=parsed_created_before,
                memory_ids=parsed_memory_ids,
                offset=offset,
                limit=min(limit, 50),
            )

            memory_access = await _get_memory_access_service()

            # Get current user context for access control
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            result = await memory_access.search(
                user_id=user_id,
                query=search_input.query,
                username=search_input.username,
                type=search_input.type.value if search_input.type else None,
                tags=search_input.tags,
                importance_min=search_input.importance_min,
                importance_max=search_input.importance_max,
                created_after=search_input.created_after,
                created_before=search_input.created_before,
                memory_ids=search_input.memory_ids,
                offset=search_input.offset,
                limit=search_input.limit,
                requesting_user_id=user_id,
                requesting_org_id=org_id,
                memory_scope=memory_scope,
                include_archived=include_archived,
            )

            # Search results are intentionally NOT logged as memory access.
            # A search only returns a ranked window; it is not evidence the
            # caller used the memory. The old `search_result` logging wrote one
            # row per returned memory, inflated access counts, saturated
            # vitality scoring, and resurrected archived memories back to
            # 'active' (via `log_batch_access`). Direct reads — `get_memory` /
            # `get_memories` — still log a `view`; that remains the signal of
            # actual use.

            # Serialize the results
            serialized = {
                "memories": [_serialize_truncated_memory(m) for m in result["memories"]],
                "total_count": result["total_count"],
                "offset": result["offset"],
                "limit": result["limit"],
                "has_more": result["has_more"],
            }
            _attach_match_quality(serialized, result)

            return json.dumps(serialized, indent=2)

        except ValueError as e:
            return _error_response(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.error("search_memories failed", exc_info=e)
            return _error_response(f"Search failed: {str(e)}")

    @mcp.tool(annotations=READ_ONLY)
    async def search_memories_full(
        query: str,
        username: str | None = None,
        type: str | None = None,
        importance_min: int | None = None,
        importance_max: int | None = None,
        offset: int = 0,
        limit: int = 5,
        include_archived: bool = False,
    ) -> str:
        """Run a required-query hybrid relevance search across all memory text.

        This uses the same full-text, exact-phrase, and fuzzy word ranking as
        search_memories, without its tag/date/ID filter options.

        Args:
            query: Natural-language search query (required).
            username: Optional filter to only return memories for a specific user.
            type: Optional filter by memory type
                (experience, technical, goal, individual).
            importance_min: Optional minimum importance rating (1-10).
            importance_max: Optional maximum importance rating (1-10).
            offset: Pagination offset (default 0).
            limit: Maximum number of results to return (default 5, max 50).
            include_archived: See ``search_memories``. Default-False is a
                no-op until the ``LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED``
                rollout flag is enabled.

        Returns:
            JSON string with search results including:
            - memories: List of matching memories (content truncated to 1000 chars)
            - total_count: Total number of matching memories
            - offset: Current pagination offset
            - limit: Results per page
            - has_more: Whether more results are available
            - match_quality: ONLY on an empty text search — see
              ``search_memories``. Explains whether the zero was a genuine
              no-match or a match-quality cut, so an empty page is never read as
              proof the fact does not exist.
        """
        try:
            if not query or not query.strip():
                return _error_response("Query is required for full search")

            logger.info("search_memories_full: query=%s, type=%s", query, type)

            memory_type = MemoryType(type) if type else None

            memory_access = await _get_memory_access_service()

            # Get current user context for access control
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            result = await memory_access.search_full(
                user_id=user_id,
                query=query.strip(),
                username=username,
                type=memory_type.value if memory_type else None,
                importance_min=importance_min,
                importance_max=importance_max,
                offset=offset,
                limit=min(limit, 50),
                requesting_user_id=user_id,
                requesting_org_id=org_id,
                memory_scope=memory_scope,
                include_archived=include_archived,
            )

            # Search results are intentionally NOT logged as access — see the
            # note in `search_memories` above.

            serialized = {
                "memories": [_serialize_truncated_memory(m) for m in result["memories"]],
                "total_count": result["total_count"],
                "offset": result["offset"],
                "limit": result["limit"],
                "has_more": result["has_more"],
            }
            _attach_match_quality(serialized, result)

            return json.dumps(serialized, indent=2)

        except ValueError as e:
            return _error_response(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.error("search_memories_full failed", exc_info=e)
            return _error_response(f"Full search failed: {str(e)}")

    # Built explicitly (not from __doc__) so the advertised numbers and remedy
    # are derived from the single source-of-truth constants.
    update_memory_description = f"""Update an existing memory.

    CONTENT IS REPLACED WHOLESALE. update_memory overwrites `content`; it
    does not append. The shrink guard (ContentShrinkError) rejects an
    unguarded replacement that materially shortens the stored content.
    The safe form is append-first: re-read the memory with get_memory, then
    pass the existing content plus a dated addition, e.g.
    existing_content + "\\n\\n## 2026-11-04\\n" + new_note. Pass
    `expected_version` only for an intentional rewrite, and only with the
    version you just read (a stale value raises a version conflict).

    Args:
        memory_id: The UUID of the memory to update.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
        content: Optional new content. Replaces the stored content
            wholesale; see the note above before using it.
        tags: Optional new list of tags (replaces existing tags).
        importance: Optional new importance rating (1-10).
        related_memory_ids: Optional new list of related memory UUIDs
            (replaces existing). Every id must exist and must not be
            soft-deleted; one invalid entry aborts the whole update, and
            the error names that entry so you can remove or replace it
            and retry.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
        metadata: Optional new metadata for non-goal memories. Must match
            the memory's type schema (see create_memory). Technical
            memories must keep at least one non-empty anchor field in
            metadata: category, repo, directory, filename, language,
            code_snippet, or version_info — this is enforced against the
            resulting metadata, including the stored metadata when you
            omit this argument. Goal metadata is protected; use
            update_goal_milestone (passing this memory_id) for milestones.
        expected_version: Optional optimistic lock. If provided, the update only succeeds
            if the memory's current version matches this value. Use this to prevent
            concurrent updates from overwriting each other, or to confirm an
            intentional destructive rewrite of `content`. Get the current version
            from the memory's "version" field.

    Length limits: technical memories are capped at
    {TECHNICAL_MEMORY_MAX_CONTENT_CHARS:,} characters; any memory's content
    is capped at {MAX_MEMORY_CONTENT_CHARS:,} characters absolute. Do not trim
    real detail just to fit the cap — if the subject genuinely needs more
    room, it is too big for a memory. If your content is larger:
    {MEMORY_CONTENT_LIMIT_REMEDY}
    Keep one memory per distinct subject: split into focused memories rather
    than padding one large memory.

    Returns:
        JSON string with the updated memory, or an error if not found or version conflict.
    """

    @mcp.tool(description=update_memory_description, annotations=MUTATING)
    async def update_memory(
        memory_id: str,
        content: str | None = None,
        tags: list[str] | None = None,
        importance: int | None = None,
        related_memory_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> str:
        """Update an existing memory (contract in update_memory_description)."""
        try:
            uuid_id = UUID(memory_id)

            logger.info("update_memory: id=%s", memory_id)

            repo = await _get_repository()

            # Get current user context for ownership check
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            if user_id is None:
                return _error_response("Authentication required to update memories")

            # Get old values before update for audit (also needed for metadata validation)
            # Use get_accessible to ensure user can at least see this memory
            old_memory = await repo.get_accessible(uuid_id, user_id, org_id, memory_scope=memory_scope)
            if old_memory is None:
                return _error_response(f"Memory not found or not accessible: {memory_id}")

            # A user-scoped key runs on behalf of exactly one user: it acts
            # as that user even though its owning account has the daemon
            # role. Daemon-wide maintenance therefore requires an unscoped
            # (or org_shared_only) key, never the role alone. Unscoped
            # admins/owners may maintain daemon-authored memories, but not
            # ordinary memories belonging to another human.
            can_maintain_daemon_memory = (
                user_role == "daemon" and memory_scope != "user"
            ) or (
                user_role in {"admin", "owner"}
                and memory_scope is None
                and await repo.is_daemon_authored(old_memory)
            )
            if old_memory.get("user_id") != user_id and not can_maintain_daemon_memory:
                return _error_response("Permission denied: only the owner can update this memory")

            if old_memory["type"] == "goal" and metadata is not None:
                return _error_response(
                    "Goal metadata cannot be updated through update_memory "
                    f"(memory {memory_id}). Use update_goal_milestone with "
                    f"memory_id='{memory_id}' and the milestone index and status "
                    "to update one goal milestone."
                )

            # Enforce on the resulting content: a tags/metadata-only update of
            # a grandfathered over-limit row must fail with the same error.
            try:
                validate_memory_content_size(
                    old_memory["type"],
                    content if content is not None else old_memory.get("content"),
                )
            except MemoryContentTooLargeError as e:
                return _error_response(str(e))

            # Validate metadata if provided
            validated_metadata = metadata
            if metadata is not None:
                metadata_for_validation = metadata
                if old_memory["type"] == "goal":
                    metadata_for_validation = {
                        **(old_memory.get("metadata") or {}),
                        **metadata,
                    }
                validated_metadata = validate_metadata(
                    old_memory["type"], metadata_for_validation
                )
                validated_metadata = repo.normalize_metadata_for_storage(
                    old_memory["type"], validated_metadata
                )
                duplicate = await repo.find_duplicate_technical_file_memory(
                    metadata=validated_metadata,
                    requesting_user_id=user_id,
                    requesting_org_id=org_id,
                    memory_scope=memory_scope,
                    exclude_id=uuid_id,
                )
                if duplicate is not None:
                    scope = repo._technical_file_scope(validated_metadata)
                    if scope is not None:
                        return _error_response(
                            DuplicateTechnicalMemoryError(
                                existing_memory=duplicate,
                                repo=scope["repo"],
                                filename=scope["filename"],
                            ).message
                        )

            try:
                validate_memory_content_quality(
                    old_memory["type"],
                    content if content is not None else old_memory["content"],
                    metadata=(
                        validated_metadata
                        if metadata is not None
                        else old_memory.get("metadata")
                    ),
                    tags=tags if tags is not None else old_memory.get("tags"),
                )
            except ValueError as e:
                if "anchors the knowledge" in str(e):
                    # Update-specific remedy: create_memory's "use
                    # type='experience'" advice cannot be followed here.
                    return _error_response(
                        f"Memory {memory_id} is a technical memory and must keep "
                        "at least one non-empty technical anchor in metadata: "
                        + ", ".join(
                            f"metadata.{field}"
                            for field in TECHNICAL_MEMORY_ANCHOR_FIELDS
                        )
                        + ". Call update_memory again with metadata containing "
                        "one of these fields (for example "
                        "metadata={'filename': 'src/lucent/db/memory.py'})."
                    )
                return _error_response(f"Invalid input: {str(e)}")

            update_input = UpdateMemoryInput(
                content=content,
                tags=tags,
                importance=importance,
                related_memory_ids=[UUID(uid) for uid in related_memory_ids]
                if related_memory_ids
                else None,
                metadata=validated_metadata,
            )

            result = await repo.update(
                memory_id=uuid_id,
                content=update_input.content,
                tags=update_input.tags,
                importance=update_input.importance,
                related_memory_ids=update_input.related_memory_ids,
                metadata=update_input.metadata,
                expected_version=expected_version,
                organization_id=org_id,
                user_id=user_id,
            )

            if result is None:
                return _error_response(f"Memory not found: {memory_id}")

            # Build audit log entry
            changed_fields = []
            old_values = {}
            new_values = {}

            if content is not None and old_memory["content"] != content:
                changed_fields.append("content")
                old_values["content"] = old_memory["content"]
                new_values["content"] = content

            if tags is not None and old_memory["tags"] != tags:
                changed_fields.append("tags")
                old_values["tags"] = old_memory["tags"]
                new_values["tags"] = tags

            if importance is not None and old_memory["importance"] != importance:
                changed_fields.append("importance")
                old_values["importance"] = old_memory["importance"]
                new_values["importance"] = importance

            if metadata is not None and old_memory["metadata"] != validated_metadata:
                changed_fields.append("metadata")
                old_values["metadata"] = old_memory["metadata"]
                new_values["metadata"] = validated_metadata

            if related_memory_ids is not None:
                old_related = [str(uid) for uid in old_memory["related_memory_ids"]]
                if old_related != related_memory_ids:
                    changed_fields.append("related_memory_ids")
                    old_values["related_memory_ids"] = old_related
                    new_values["related_memory_ids"] = related_memory_ids

            # Log the update with version snapshot
            if changed_fields:
                audit_repo = await _get_audit_repository()
                await audit_repo.log(
                    memory_id=uuid_id,
                    action_type="update",
                    user_id=user_id,
                    organization_id=org_id,
                    changed_fields=changed_fields,
                    old_values=old_values,
                    new_values=new_values,
                    context=_get_audit_context(),
                    version=result["version"],
                    snapshot=_build_snapshot(result),
                )

            return json.dumps(_serialize_memory(result), indent=2)

        except ContentShrinkError as e:
            logger.warning(
                "update_memory shrink guard: id=%s, existing=%d, new=%d",
                memory_id,
                e.existing_length,
                e.new_length,
            )
            return _error_response(
                f"Refusing to replace {e.existing_length} characters of content "
                f"with {e.new_length}. Re-read the memory with get_memory, "
                f"preserve the existing content, and append new information. "
                f"If a destructive rewrite is genuinely intended, pass "
                f"expected_version to confirm it."
            )
        except VersionConflictError as e:
            logger.warning(
                "update_memory version conflict: id=%s, expected=%s, actual=%s",
                memory_id,
                e.expected_version,
                e.actual_version,
            )
            return _error_response(
                f"Version conflict: memory was modified by another process. "
                f"Expected version {e.expected_version}, current version {e.actual_version}. "
                f"Re-read the memory and retry."
            )
        except MemoryContentTooLargeError as e:
            return _error_response(str(e))
        except ValueError as e:
            return _error_response(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.error("update_memory failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to update memory: {str(e)}")

    @mcp.tool(annotations=MUTATING)
    async def update_goal_milestone(
        memory_id: str,
        milestone_index: int,
        status: str,
        expected_version: int | None = None,
    ) -> str:
        """Update one goal milestone without replacing the goal's metadata.

        Use this bounded operation for deliberate milestone transitions. It
        preserves all other milestones and goal fields, records a completion
        timestamp for `completed`, and derives terminal goal status safely.

        Args:
            memory_id: The UUID of the goal memory whose milestone is updated.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
        """
        try:
            uuid_id = UUID(memory_id)
            repo = await _get_repository()
            user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
            if user_id is None:
                return _error_response("Authentication required to update memories")

            old_memory = await repo.get_accessible(
                uuid_id, user_id, org_id, memory_scope=memory_scope
            )
            if old_memory is None:
                return _error_response(f"Memory not found or not accessible: {memory_id}")
            # Same rule as update_memory: the daemon role grants cross-user
            # authority only to a genuinely daemon-wide (unscoped or
            # org_shared_only) key, not to a user-scoped one.
            can_maintain_daemon_memory = (
                user_role == "daemon" and memory_scope != "user"
            ) or (
                user_role in {"admin", "owner"}
                and memory_scope is None
                and await repo.is_daemon_authored(old_memory)
            )
            if old_memory.get("user_id") != user_id and not can_maintain_daemon_memory:
                return _error_response("Permission denied: only the owner can update this memory")

            result = await repo.update_goal_milestone(
                uuid_id, milestone_index, status, expected_version, org_id=str(org_id)
            )
            if result is None:
                return _error_response(f"Memory not found: {memory_id}")

            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=uuid_id,
                action_type="update",
                user_id=user_id,
                organization_id=org_id,
                changed_fields=["metadata"],
                old_values={"metadata": old_memory["metadata"]},
                new_values={"metadata": result["metadata"]},
                context=_get_audit_context(),
                notes=f"Bounded goal milestone update: {milestone_index} → {status}",
                version=result["version"],
                snapshot=_build_snapshot(result),
            )
            return json.dumps(_serialize_memory(result), indent=2)
        except VersionConflictError as exc:
            return _error_response(
                f"Version conflict: expected version {exc.expected_version}, "
                f"current version {exc.actual_version}. Re-read and retry."
            )
        except ValueError as exc:
            return _error_response(f"Invalid input: {str(exc)}")
        except Exception as exc:
            logger.error("update_goal_milestone failed: id=%s", memory_id, exc_info=exc)
            return _error_response(f"Failed to update goal milestone: {str(exc)}")

    async def _toggle_pin(memory_id: str, *, pin: bool) -> str:
        """Shared implementation for pin_memory / unpin_memory.

        Adds or removes the ``pinned`` tag idempotently with the same ACL rules
        as ``update_memory``. Bumps the memory version and emits a structured
        log line ("memory.pinned" / "memory.unpinned") with memory_id and
        caller user_id.
        """
        action = "pin" if pin else "unpin"
        log_event = "memory.pinned" if pin else "memory.unpinned"
        try:
            uuid_id = UUID(memory_id)

            repo = await _get_repository()

            user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()

            if user_id is None:
                return _error_response(f"Authentication required to {action} memories")

            old_memory = await repo.get_accessible(
                uuid_id, user_id, org_id, memory_scope=memory_scope
            )
            if old_memory is None:
                return _error_response(f"Memory not found or not accessible: {memory_id}")

            # Same ACL as update_memory: owner, or a genuinely daemon-wide
            # (unscoped / org_shared_only) daemon key. A user-scoped key is
            # owned by the daemon account but acts as the scoped user, so the
            # role alone must not widen its reach.
            can_maintain_daemon_memory = (
                user_role == "daemon" and memory_scope != "user"
            )
            if (
                old_memory.get("user_id") != user_id
                and not can_maintain_daemon_memory
            ):
                return _error_response(
                    f"Permission denied: only the owner can {action} this memory"
                )

            current_tags = list(old_memory.get("tags") or [])
            if pin:
                if "pinned" in current_tags:
                    new_tags = current_tags  # idempotent — no change
                    changed = False
                else:
                    new_tags = current_tags + ["pinned"]
                    changed = True
            else:
                if "pinned" not in current_tags:
                    new_tags = current_tags
                    changed = False
                else:
                    new_tags = [t for t in current_tags if t != "pinned"]
                    changed = True

            # Always call update so the version bumps even on idempotent calls,
            # matching update_memory semantics for visibility/auditability.
            result = await repo.update(
                memory_id=uuid_id,
                tags=new_tags,
                organization_id=org_id,
                user_id=user_id,
            )

            if result is None:
                return _error_response(f"Memory not found: {memory_id}")

            logger.info(
                "%s memory_id=%s caller=%s changed=%s",
                log_event,
                memory_id,
                user_id,
                changed,
            )

            if changed:
                audit_repo = await _get_audit_repository()
                await audit_repo.log(
                    memory_id=uuid_id,
                    action_type="update",
                    user_id=user_id,
                    organization_id=org_id,
                    changed_fields=["tags"],
                    old_values={"tags": current_tags},
                    new_values={"tags": new_tags},
                    context=_get_audit_context(),
                    version=result["version"],
                    snapshot=_build_snapshot(result),
                )

            return json.dumps(_serialize_memory(result), indent=2)

        except ValueError as e:
            return _error_response(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.error("%s_memory failed: id=%s", action, memory_id, exc_info=e)
            return _error_response(f"Failed to {action} memory: {str(e)}")

    @mcp.tool()
    async def pin_memory(memory_id: str) -> str:
        """Pin a memory so it is hard-exempt from consolidation and forgetting.

        Adds the ``pinned`` tag to the memory (idempotent — pinning an already
        pinned memory is a no-op that still bumps the version). Pinned memories
        are short-circuited out of consolidation/forgetting candidate selection
        in addition to the existing individual + active-goal exemptions. ACL is
        the same as ``update_memory``: only the owner (or a daemon-role caller
        in the same org) may pin a memory.

        Args:
            memory_id: The UUID of the memory to pin.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string with the updated memory, or an error if not found / not
            accessible / permission denied.
        """
        return await _toggle_pin(memory_id, pin=True)

    @mcp.tool()
    async def unpin_memory(memory_id: str) -> str:
        """Unpin a memory, re-enabling normal lifecycle transitions.

        Removes the ``pinned`` tag from the memory (idempotent — unpinning a
        memory that was not pinned is a no-op). ACL matches ``update_memory``:
        only the owner (or a daemon-role caller in the same org) may unpin.

        Args:
            memory_id: The UUID of the memory to unpin.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string with the updated memory, or an error if not found / not
            accessible / permission denied.
        """
        return await _toggle_pin(memory_id, pin=False)

    @mcp.tool(annotations=MUTATING)
    async def delete_memory(memory_id: str) -> str:
        """Delete a memory (soft delete - can be recovered).

        NOTE: Individual memories cannot be deleted via this tool - they are
        automatically deleted when users are removed from the system.

        Args:
            memory_id: The UUID of the memory to delete.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string indicating success or failure.
        """
        try:
            uuid_id = UUID(memory_id)

            logger.info("delete_memory: id=%s", memory_id)

            repo = await _get_repository()

            # Get current user context for ownership check
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            if user_id is None:
                return _error_response("Authentication required to delete memories")

            # Get memory info before deletion for audit
            # Use get_accessible to ensure user can at least see this memory
            old_memory = await repo.get_accessible(uuid_id, user_id, org_id, memory_scope=memory_scope)
            if old_memory is None:
                return _error_response(f"Memory not found or not accessible: {memory_id}")

            # Check ownership OR MEMORY_DELETE_ANY permission
            if old_memory.get("user_id") != user_id:
                from lucent.rbac import Permission, Role, has_permission

                role = Role.from_string(user_role or "member")
                if not has_permission(role, Permission.MEMORY_DELETE_ANY):
                    return _error_response(
                        "Permission denied: only the owner can delete this memory"
                    )

            # Individual memories cannot be deleted via MCP
            # - they are deleted when users are removed
            if old_memory.get("type") == "individual":
                return _error_response(
                    "Individual memories cannot be deleted directly."
                    " They are automatically deleted when users"
                    " are removed from the system."
                )

            success = await repo.delete(
                uuid_id,
                ldr_canonical_id=_extract_ldr_canonical_id(old_memory),
                force_delete_compliance=False,
                organization_id=org_id,
                user_id=user_id,
            )

            if not success:
                return _error_response(f"Memory not found: {memory_id}")

            # Log the deletion with final snapshot
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=uuid_id,
                action_type="delete",
                user_id=user_id,
                organization_id=org_id,
                old_values={
                    "content": old_memory["content"],
                    "tags": old_memory["tags"],
                    "importance": old_memory["importance"],
                },
                context=_get_audit_context(),
                snapshot=_build_snapshot(old_memory),
            )

            return json.dumps(
                {
                    "success": True,
                    "message": f"Memory {memory_id} has been deleted",
                }
            )

        except ValueError as e:
            return _error_response(f"Invalid memory ID format: {str(e)}")
        except Exception as e:
            logger.error("delete_memory failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to delete memory: {str(e)}")

    @mcp.tool(annotations=READ_ONLY)
    async def get_existing_tags(
        username: str | None = None,
        type: str | None = None,
        limit: int = 50,
    ) -> str:
        """Get existing tags in the memory system with usage counts.

        Use this tool before creating memories to see what tags already exist,
        promoting consistency and reuse of existing tags.

        Args:
            username: Optional filter to only show tags used by a specific user.
            type: Optional filter by memory type
                (experience, technical, goal, individual).
            limit: Maximum number of tags to return (default 50, max 100).

        Returns:
            JSON string with list of {tag, count} sorted by usage count descending.
        """
        try:
            # Get current user context for access control
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            memory_access = await _get_memory_access_service(user_role)

            result = await memory_access.get_existing_tags(
                user_id=user_id,
                username=username,
                type=type,
                limit=min(limit, 100),
                requesting_user_id=user_id,
                requesting_org_id=org_id,
                memory_scope=memory_scope,
            )

            return json.dumps(
                {
                    "tags": result,
                    "total_returned": len(result),
                },
                indent=2,
            )

        except Exception as e:
            logger.error("get_existing_tags failed", exc_info=e)
            return _error_response(f"Failed to get tags: {str(e)}")

    @mcp.tool()
    async def get_tag_suggestions(
        query: str,
        username: str | None = None,
        limit: int = 10,
    ) -> str:
        """Get tag suggestions based on fuzzy matching against existing tags.

        Use this tool when you have a tag in mind but want to check if a similar
        tag already exists to promote consistency.

        Args:
            query: The tag text to search for (partial matches supported).
            username: Optional filter to only search tags used by a specific user.
            limit: Maximum number of suggestions (default 10, max 25).

        Returns:
            JSON string with list of {tag, count, similarity} sorted by similarity descending.
        """
        try:
            if not query or not query.strip():
                return _error_response("Query is required")

            # Get current user context for access control
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            memory_access = await _get_memory_access_service(user_role)

            result = await memory_access.get_tag_suggestions(
                user_id=user_id,
                query=query.strip(),
                username=username,
                limit=min(limit, 25),
                requesting_user_id=user_id,
                requesting_org_id=org_id,
                memory_scope=memory_scope,
            )

            return json.dumps(
                {
                    "suggestions": result,
                    "query": query.strip(),
                    "total_returned": len(result),
                },
                indent=2,
            )

        except Exception as e:
            logger.error("get_tag_suggestions failed", exc_info=e)
            return _error_response(f"Failed to get tag suggestions: {str(e)}")

    @mcp.tool()
    async def get_memory_versions(
        memory_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> str:
        """Get the version history for a memory.

        Returns a list of all versions with timestamps, who made each change,
        what fields were changed, and whether a restorable snapshot exists.
        Use this to review the history of changes to a memory or to find
        a specific version to restore.

        Args:
            memory_id: The UUID of the memory to get versions for.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
            limit: Maximum number of versions to return (default 20, max 50).
            offset: Pagination offset (default 0).

        Returns:
            JSON string with:
            - versions: List of version entries with version number, action, timestamp, changes
            - current_version: The memory's current version number
            - total_count: Total number of versions
            - has_more: Whether more versions are available
        """
        try:
            uuid_id = UUID(memory_id)
            repo = await _get_repository()
            audit_repo = await _get_audit_repository()

            # Verify the user can access this memory
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            if user_id is None:
                return _error_response("Authentication required")

            memory = await repo.get_accessible(uuid_id, user_id, org_id, memory_scope=memory_scope)
            if memory is None:
                return _error_response(f"Memory not found or not accessible: {memory_id}")

            result = await audit_repo.get_versions(
                memory_id=uuid_id,
                limit=min(limit, 50),
                offset=offset,
                organization_id=org_id,
                user_id=user_id,
            )

            versions = []
            for entry in result["versions"]:
                versions.append(
                    {
                        "version": entry["version"],
                        "action_type": entry["action_type"],
                        "created_at": entry["created_at"].isoformat()
                        if entry["created_at"]
                        else None,
                        "changed_fields": entry["changed_fields"],
                        "has_snapshot": entry.get("snapshot") is not None,
                        "user_id": str(entry["user_id"]) if entry.get("user_id") else None,
                        "notes": entry.get("notes"),
                    }
                )

            return json.dumps(
                {
                    "memory_id": memory_id,
                    "current_version": memory["version"],
                    "versions": versions,
                    "total_count": result["total_count"],
                    "offset": result["offset"],
                    "limit": result["limit"],
                    "has_more": result["has_more"],
                },
                indent=2,
            )

        except ValueError as e:
            return _error_response(f"Invalid memory ID format: {e}")
        except Exception as e:
            logger.error("get_memory_versions failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to get memory versions: {e}")

    @mcp.tool()
    async def restore_memory_version(
        memory_id: str,
        version: int,
    ) -> str:
        """Restore a memory to a previous version.

        This creates a new version with the content from the specified historical
        version. The restore is logged as a new audit entry so version history
        is never lost.

        Only the owner of the memory can restore versions.

        Args:
            memory_id: The UUID of the memory to restore.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
            version: The version number to restore to.

        Returns:
            JSON string with the restored memory, or an error if the version
            doesn't exist or doesn't have a snapshot.
        """
        try:
            uuid_id = UUID(memory_id)
            repo = await _get_repository()
            audit_repo = await _get_audit_repository()

            # Verify ownership
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            if user_id is None:
                return _error_response("Authentication required to restore memories")

            memory = await repo.get_accessible(uuid_id, user_id, org_id, memory_scope=memory_scope)
            if memory is None:
                return _error_response(f"Memory not found or not accessible: {memory_id}")

            if memory.get("user_id") != user_id:
                return _error_response("Permission denied: only the owner can restore versions")

            if memory["version"] == version:
                return _error_response(f"Memory is already at version {version}")

            # Get the target version's snapshot
            version_entry = await audit_repo.get_version_snapshot(uuid_id, version, organization_id=org_id, user_id=user_id)
            if version_entry is None:
                return _error_response(f"Version {version} not found for this memory")

            snapshot = version_entry.get("snapshot")
            if snapshot is None:
                return _error_response(
                    f"Version {version} does not have a restorable snapshot. "
                    "Snapshots are only available for versions "
                    "created after versioning was enabled."
                )

            # Apply the snapshot. Guard the restore with the version read a
            # moment ago so a concurrent write fails loudly instead of being
            # silently overwritten by the restore.
            result = await repo.update(
                memory_id=uuid_id,
                content=snapshot.get("content"),
                tags=snapshot.get("tags"),
                importance=snapshot.get("importance"),
                metadata=snapshot.get("metadata"),
                related_memory_ids=[UUID(uid) for uid in snapshot.get("related_memory_ids", [])],
                expected_version=memory["version"],
                organization_id=org_id,
                user_id=user_id,
            )

            if result is None:
                return _error_response("Failed to apply restore")

            # Log the restore as a new version
            await audit_repo.log(
                memory_id=uuid_id,
                action_type="restore",
                user_id=user_id,
                organization_id=org_id,
                old_values=_build_snapshot(memory),
                new_values=snapshot,
                context=_get_audit_context(),
                notes=f"Restored to version {version}",
                version=result["version"],
                snapshot=_build_snapshot(result),
            )

            return json.dumps(
                {
                    **_serialize_memory(result),
                    "restored_from_version": version,
                    "message": (
                        f"Memory restored to version {version} (now at version {result['version']})"
                    ),
                },
                indent=2,
            )

        except ValueError as e:
            return _error_response(f"Invalid input: {e}")
        except Exception as e:
            logger.error("restore_memory_version failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to restore memory version: {e}")

    # Sharing tools.
    #
    # These were registered only in team mode, so a single-organization
    # instance had no way to share a memory with a colleague through MCP even
    # though the permission model already allowed it. Registration is now
    # unconditional; the tools enforce ``Permission.MEMORY_SHARE`` (which every
    # human role has) and the access-control layer decides visibility.

    @mcp.tool()
    async def share_memory(memory_id: str) -> str:
        """Share a memory with other users in your organization.

        Only the owner of the memory can share it. Once shared, other users
        in the same organization will be able to see this memory in their
        search results.

        Args:
            memory_id: The UUID of the memory to share.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string with the updated memory showing shared=true, or an error.
        """
        try:
            # Get current user context
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            if user_id is None:
                return _error_response("Authentication required to share memories")

            repo = await _get_repository()

            existing = await repo.get_accessible(
                UUID(memory_id),
                user_id,
                org_id,
                memory_scope=memory_scope,
            )
            if existing is None or existing.get("user_id") != user_id:
                return _error_response(
                    "Memory not found or you are not the owner."
                    " Only the owner can share a memory."
                )

            duplicate = await repo.find_duplicate_technical_file_memory(
                metadata=existing.get("metadata"),
                requesting_user_id=user_id,
                requesting_org_id=org_id,
                exclude_id=UUID(memory_id),
            )
            if duplicate is not None:
                scope = repo._technical_file_scope(existing.get("metadata"))
                if scope is not None:
                    return _error_response(
                        DuplicateTechnicalMemoryError(
                            existing_memory=duplicate,
                            repo=scope["repo"],
                            filename=scope["filename"],
                        ).message
                    )

            result = await repo.set_shared(
                memory_id=UUID(memory_id),
                user_id=user_id,
                shared=True,
                organization_id=org_id,
            )

            if result is None:
                return _error_response(
                    "Memory not found or you are not the owner."
                    " Only the owner can share a memory."
                )

            # Log the share action
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=UUID(memory_id),
                action_type="share",
                user_id=user_id,
                organization_id=org_id,
                changed_fields=["shared"],
                old_values={"shared": False},
                new_values={"shared": True},
                context=_get_audit_context(),
            )

            return json.dumps(_serialize_memory(result), indent=2)

        except ValueError as e:
            return _error_response(f"Invalid memory_id: {str(e)}")
        except Exception as e:
            logger.error("share_memory failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to share memory: {str(e)}")

    @mcp.tool()
    async def unshare_memory(memory_id: str) -> str:
        """Stop sharing a memory with your organization.

        Only the owner of the memory can unshare it. Once unshared, the memory
        will only be visible to the owner.

        Args:
            memory_id: The UUID of the memory to unshare.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.

        Returns:
            JSON string with the updated memory showing shared=false, or an error.
        """
        try:
            # Get current user context
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            if user_id is None:
                return _error_response("Authentication required to unshare memories")

            repo = await _get_repository()

            result = await repo.set_shared(
                memory_id=UUID(memory_id),
                user_id=user_id,
                shared=False,
                organization_id=org_id,
            )

            if result is None:
                return _error_response(
                    "Memory not found or you are not the owner."
                    " Only the owner can unshare a memory."
                )

            # Log the unshare action
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=UUID(memory_id),
                action_type="unshare",
                user_id=user_id,
                organization_id=org_id,
                changed_fields=["shared"],
                old_values={"shared": True},
                new_values={"shared": False},
                context=_get_audit_context(),
            )

            return json.dumps(_serialize_memory(result), indent=2)

        except ValueError as e:
            return _error_response(f"Invalid memory_id: {str(e)}")
        except Exception as e:
            logger.error("unshare_memory failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to unshare memory: {str(e)}")

    @mcp.tool()
    async def create_daemon_task(
        description: str,
        agent_type: str = "code",
        context: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        """Create a new daemon task for autonomous processing.

        Submits a task that will be picked up by the daemon's cognitive cycle.
        The task is stored as a memory tagged with 'daemon-task' and 'pending'.

        Args:
            description: What the daemon should do. Be specific and actionable.
            agent_type: Type of agent to handle the task. One of: research, code,
                memory, reflection, documentation, planning. Default: code.
            context: Optional additional context or constraints for the agent.
            tags: Optional extra tags for categorization.

        Returns:
            JSON string with the created task including its ID and status.
        """
        valid_agent_types = {
            "research",
            "code",
            "memory",
            "reflection",
            "documentation",
            "planning",
        }

        if agent_type not in valid_agent_types:
            return _error_response(
                f"Invalid agent_type '{agent_type}'. Must be one of:"
                f" {', '.join(sorted(valid_agent_types))}"
            )

        try:
            repo = await _get_repository()
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            if user_id is None:
                return _error_response("Authentication required")

            # Build tags
            memory_tags = ["daemon-task", "daemon", "pending", agent_type]
            if tags:
                memory_tags.extend(tags)

            # Build metadata
            metadata: dict[str, Any] = {
                "category": "daemon-task",
                "submitted_by": str(user_id),
                "source": "mcp",
            }
            if context:
                metadata["context"] = context

            result = await repo.create(
                # Stored attribution is derived from user_id, not from text.
                username=None,
                type="technical",
                content=description,
                tags=memory_tags,
                importance=5,
                metadata=metadata,
                user_id=user_id,
                organization_id=org_id,
            )

            # Audit
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=result["id"],
                action_type="create",
                user_id=user_id,
                organization_id=org_id,
                context={**_get_audit_context(), "action": "create_daemon_task"},
                version=result.get("version", 1),
                snapshot=_build_snapshot(result),
            )

            return json.dumps(_serialize_memory(result), indent=2)

        except Exception as e:
            logger.error("create_daemon_task failed", exc_info=e)
            return _error_response(f"Failed to create daemon task: {str(e)}")

    @mcp.tool()
    async def claim_task(
        memory_id: str,
        instance_id: str,
    ) -> str:
        """Atomically claim a pending daemon task for a specific instance.

        Uses database-level locking to prevent race conditions between daemon
        instances. Only succeeds if the memory has a 'pending' tag and no
        existing claim. On success, replaces 'pending' with
        'claimed-by-{instance_id}' in the tags.

        Args:
            memory_id: The UUID of the task memory to claim.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
            instance_id: The unique identifier of the claiming daemon instance.

        Returns:
            JSON string with the claimed memory if successful, or an error if
            the task was already claimed or is not pending.
        """
        try:
            uuid_id = UUID(memory_id)
            repo = await _get_repository()

            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            if user_id is None:
                return _error_response("Authentication required")

            # Anti-spoofing V3: verify task belongs to caller's org before claiming
            task_memory = await repo.get_accessible(uuid_id, user_id, org_id, memory_scope=memory_scope)
            if task_memory is None:
                return _error_response(
                    f"Could not claim task {memory_id}: not found or not accessible."
                )

            result = await repo.claim_task(
                memory_id=uuid_id,
                instance_id=instance_id,
                org_id=str(org_id),
            )

            if result is None:
                return _error_response(
                    f"Could not claim task {memory_id}: "
                    "either not found, not pending, or already claimed by another instance."
                )

            # Audit the claim
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=uuid_id,
                action_type="update",
                user_id=user_id,
                organization_id=org_id,
                changed_fields=["tags"],
                old_values={"tags": "pending"},
                new_values={"tags": f"claimed-by-{instance_id}"},
                context={
                    **_get_audit_context(),
                    "action": "claim_task",
                    "instance_id": instance_id,
                },
                version=result["version"],
                snapshot=_build_snapshot(result),
            )

            return json.dumps(_serialize_memory(result), indent=2)

        except ValueError as e:
            return _error_response(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.error("claim_task failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to claim task: {str(e)}")

    @mcp.tool()
    async def release_claim(
        memory_id: str,
        instance_id: str | None = None,
    ) -> str:
        """Release a claimed daemon task back to pending state.

        If instance_id is provided, only releases the task if it was claimed by
        that specific instance. If not provided, releases any claim.

        Args:
            memory_id: The UUID of the task memory to release.
                IDs are 36-character UUIDs and are always returned in full. Pass the value
                verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
                and never rebuild it from memory of a previous turn. If you only have a short
                form, re-read the record that owns the id.
            instance_id: Optional — only release if claimed by this instance.

        Returns:
            JSON string with the released memory, or an error.
        """
        try:
            uuid_id = UUID(memory_id)
            repo = await _get_repository()

            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            if user_id is None:
                return _error_response("Authentication required")

            # Anti-spoofing V3: verify task belongs to caller's org before releasing
            task_memory = await repo.get_accessible(uuid_id, user_id, org_id, memory_scope=memory_scope)
            if task_memory is None:
                return _error_response(
                    f"Could not release task {memory_id}: not found or not accessible."
                )

            result = await repo.release_claim(
                memory_id=uuid_id,
                instance_id=instance_id,
                org_id=str(org_id),
            )

            if result is None:
                return _error_response(
                    f"Could not release task {memory_id}: not found or not claimed"
                    + (f" by {instance_id}" if instance_id else "")
                    + "."
                )

            # Audit the release
            audit_repo = await _get_audit_repository()
            await audit_repo.log(
                memory_id=uuid_id,
                action_type="update",
                user_id=user_id,
                organization_id=org_id,
                changed_fields=["tags"],
                old_values={"tags": f"claimed-by-{instance_id}" if instance_id else "claimed"},
                new_values={"tags": "pending"},
                context={
                    **_get_audit_context(),
                    "action": "release_claim",
                    "instance_id": instance_id,
                },
                version=result["version"],
                snapshot=_build_snapshot(result),
            )

            return json.dumps(_serialize_memory(result), indent=2)

        except ValueError as e:
            return _error_response(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.error("release_claim failed: id=%s", memory_id, exc_info=e)
            return _error_response(f"Failed to release claim: {str(e)}")

    @mcp.tool()
    async def export_memories(
        type: str | None = None,
        tags: list[str] | None = None,
        importance_min: int | None = None,
        importance_max: int | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> str:
        """Export memories with full, untruncated content.

        Returns all matching memories without content truncation or pagination,
        suitable for backup or migration. Access-controlled: only returns memories
        you own or that are shared within your organization.

        Args:
            type: Filter by memory type (experience, technical, goal, individual).
            tags: Filter by tags (returns memories matching any provided tag).
            importance_min: Minimum importance (1-10).
            importance_max: Maximum importance (1-10).
            created_after: ISO 8601 datetime string — only include memories created after this time.
            created_before: ISO 8601 datetime string — only include
                memories created before this time.

        Returns:
            JSON string with export metadata and full memory records.
        """
        try:
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()

            parsed_after = datetime.fromisoformat(created_after) if created_after else None
            parsed_before = datetime.fromisoformat(created_before) if created_before else None

            repo = await _get_repository()
            memories = await repo.export(
                type=type,
                tags=tags,
                importance_min=importance_min,
                importance_max=importance_max,
                created_after=parsed_after,
                created_before=parsed_before,
                requesting_user_id=user_id,
                requesting_org_id=org_id,
            )
            memory_access = await _get_memory_access_service()
            memories = await memory_access.filter_memories(memories, user_id)

            serialized = [_serialize_memory(m) for m in memories]

            result = {
                "metadata": {
                    "exported_at": datetime.now().isoformat(),
                    "total_count": len(serialized),
                    "filters": {
                        k: v
                        for k, v in {
                            "type": type,
                            "tags": tags,
                            "importance_min": importance_min,
                            "importance_max": importance_max,
                            "created_after": created_after,
                            "created_before": created_before,
                        }.items()
                        if v is not None
                    },
                    "format": "json",
                },
                "memories": serialized,
            }
            return json.dumps(result, indent=2)

        except ValueError as e:
            return _error_response(f"Invalid parameter: {str(e)}")
        except Exception as e:
            logger.error("export_memories failed", exc_info=e)
            return _error_response(f"Failed to export memories: {str(e)}")

    @mcp.tool()
    async def import_memories(
        memories_json: str,
    ) -> str:
        """Import memories from a previously exported JSON payload.

        Accepts a JSON string containing a list of memory objects (matching the
        format returned by export_memories). Deduplicates by content hash —
        memories with identical content, type, and username already in your
        account are skipped. All imported memories are owned by the
        authenticated user.

        Args:
            memories_json: JSON string — either a list of memory objects, or
                an export object with a "memories" key containing the list.

        Returns:
            JSON string with import summary: imported count, skipped count,
            errors, and total.
        """
        try:
            user_id, org_id, user_role, memory_scope, memory_scope_user_id = await _get_current_user_context()
            username = _get_current_username()

            # Parse input
            try:
                data = json.loads(memories_json)
            except json.JSONDecodeError as e:
                return _error_response(f"Invalid JSON: {str(e)}")

            # Accept either a raw list or an export object with "memories" key
            if isinstance(data, dict) and "memories" in data:
                memory_list = data["memories"]
            elif isinstance(data, list):
                memory_list = data
            else:
                return _error_response(
                    "Expected a JSON list of memories or an export object with a 'memories' key"
                )

            if not isinstance(memory_list, list):
                return _error_response("'memories' must be a list")

            repo = await _get_repository()
            result = await repo.import_memories(
                memories=memory_list,
                requesting_user_id=user_id,
                requesting_org_id=org_id,
                requesting_username=username,
            )

            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error("import_memories failed", exc_info=e)
            return _error_response(f"Failed to import memories: {str(e)}")

def _serialize_memory(memory: dict[str, Any]) -> dict[str, Any]:
    """Serialize a memory dict for JSON output."""
    return {
        "id": str(memory["id"]),
        "username": memory["username"],
        "type": memory["type"],
        "content": memory["content"],
        "tags": memory["tags"],
        "importance": memory["importance"],
        "related_memory_ids": [str(uid) for uid in memory["related_memory_ids"]],
        "metadata": memory["metadata"],
        "version": memory.get("version", 1),
        "created_at": memory["created_at"].isoformat() if memory["created_at"] else None,
        "updated_at": memory["updated_at"].isoformat() if memory["updated_at"] else None,
        "deleted_at": memory["deleted_at"].isoformat() if memory.get("deleted_at") else None,
        "user_id": str(memory["user_id"]) if memory.get("user_id") else None,
        "organization_id": str(memory["organization_id"])
        if memory.get("organization_id")
        else None,
        "last_accessed_at": memory["last_accessed_at"].isoformat()
        if memory.get("last_accessed_at")
        else None,
        "lifecycle_stage": memory.get("lifecycle_stage", "active"),
        "vitality_score": memory.get("vitality_score"),
        "vitality_computed_at": memory["vitality_computed_at"].isoformat()
        if memory.get("vitality_computed_at")
        else None,
    }


def _attach_match_quality(
    serialized: dict[str, Any], result: dict[str, Any]
) -> None:
    """Copy empty-result diagnostics into a tool response, if present.

    ``total_count: 0`` on its own is ambiguous — it can mean "no memory holds
    this" or "memories matched but were cut for match quality". The repository
    computes ``match_quality`` for empty text searches; surface it so the model
    can tell the difference instead of asserting a fact doesn't exist.
    """
    match_quality = result.get("match_quality")
    if not match_quality:
        return
    serialized["match_quality"] = match_quality
    serialized["notice"] = match_quality.get("hint")


def _serialize_truncated_memory(memory: dict[str, Any]) -> dict[str, Any]:
    """Serialize a truncated memory dict for JSON output."""
    return {
        "id": str(memory["id"]),
        "username": memory["username"],
        "type": memory["type"],
        "content": memory["content"],
        "content_truncated": memory["content_truncated"],
        "tags": memory["tags"],
        "importance": memory["importance"],
        "related_memory_ids": [str(uid) for uid in memory["related_memory_ids"]],
        "created_at": memory["created_at"].isoformat() if memory["created_at"] else None,
        "updated_at": memory["updated_at"].isoformat() if memory["updated_at"] else None,
        "similarity_score": memory.get("similarity_score"),
        "user_id": str(memory["user_id"]) if memory.get("user_id") else None,
        "organization_id": str(memory["organization_id"])
        if memory.get("organization_id")
        else None,
        "last_accessed_at": memory["last_accessed_at"].isoformat()
        if memory.get("last_accessed_at")
        else None,
        "lifecycle_stage": memory.get("lifecycle_stage", "active"),
    }
