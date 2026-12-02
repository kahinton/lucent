"""Memory CRUD API endpoints."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from lucent.api.deps import AuthenticatedUser
from lucent.api.models import (
    ErrorResponse,
    GoalMilestoneUpdate,
    MemoryAccessGrantCreate,
    MemoryAccessGrantListResponse,
    MemoryAccessGrantResponse,
    MemoryAccessGrantRevoke,
    MemoryCreate,
    MemoryResponse,
    MemoryUpdate,
    SuccessResponse,
    TagCount,
    TagListResponse,
    TagSuggestion,
    TagSuggestionsResponse,
)
from lucent.db import (
    AccessRepository,
    AuditRepository,
    DuplicateTechnicalMemoryError,
    MemoryRepository,
    UserRepository,
    VersionConflictError,
    get_first_memory_owner,
    get_pool,
)
from lucent.integrations.github_repo_access_service import GitHubRepoAccessService
from lucent.logging import get_logger
from lucent.models.validation import (
    MemoryContentTooLargeError,
    normalize_tags,
    validate_memory_content_quality,
    validate_metadata,
)
from lucent.rbac import Permission, Role
from lucent.security import scan_content_for_injection
from lucent.services.memory_access_service import MemoryAccessService

logger = get_logger("api.memories")


router = APIRouter()
CREATABLE_MEMORY_TYPES = ["experience", "technical", "goal"]


def _effective_memory_user_id(user: AuthenticatedUser) -> UUID:
    return user.effective_memory_user_id


def _memory_admin_override(user: AuthenticatedUser) -> bool:
    return user.role in (Role.ADMIN, Role.OWNER) and not user.is_memory_scoped


async def _effective_memory_username(user: AuthenticatedUser, pool) -> str:
    effective_user_id = _effective_memory_user_id(user)
    if effective_user_id != user.id:
        scoped_user = await UserRepository(pool).get_by_id(effective_user_id)
        if scoped_user:
            return (
                scoped_user.get("display_name")
                or scoped_user.get("email")
                or str(effective_user_id)
            )
    return user.display_name or user.email or str(user.id)


def _memory_to_response(memory: dict[str, Any]) -> MemoryResponse:
    """Convert a memory dict to a response model."""
    related_ids = memory.get("related_memory_ids") or []
    return MemoryResponse(
        id=memory["id"],
        username=memory["username"],
        type=memory["type"],
        content=memory["content"],
        tags=memory.get("tags") or [],
        importance=memory["importance"],
        related_memory_ids=[uid for uid in related_ids],
        metadata=memory.get("metadata") or {},
        created_at=memory["created_at"],
        updated_at=memory["updated_at"],
        deleted_at=memory.get("deleted_at"),
        user_id=memory.get("user_id"),
        organization_id=memory.get("organization_id"),
        last_accessed_at=memory.get("last_accessed_at"),
        access_count=memory.get("access_count", 0),
    )


async def _get_access_managed_memory(
    repo: MemoryRepository, memory_id: UUID, user: AuthenticatedUser
) -> dict[str, Any]:
    """Return a memory only when the caller may manage its read grants."""
    if user.is_memory_scoped:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Scoped credentials cannot manage memory access",
        )
    memory = await repo.get(memory_id, organization_id=user.organization_id, user_id=user.id)
    if memory is None or memory.get("organization_id") != user.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    if memory.get("user_id") != _effective_memory_user_id(user) and not _memory_admin_override(user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    return memory


def _raise_duplicate_technical_memory(error: DuplicateTechnicalMemoryError) -> None:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=error.message,
    )


@router.post(
    "",
    response_model=MemoryResponse,
    status_code=status.HTTP_201_CREATED,
    responses={400: {"model": ErrorResponse}},
)
async def create_memory(
    data: MemoryCreate,
    user: AuthenticatedUser,
) -> MemoryResponse:
    """Create a new memory."""
    user.require_permission(Permission.MEMORY_CREATE)

    pool = await get_pool()
    repo = MemoryRepository(pool)
    audit_repo = AuditRepository(pool)

    # Validate memory type
    if data.type == "individual":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Individual memories cannot be created directly."
                " They are automatically created when users are"
                " added to the system."
            ),
        )

    if data.type not in CREATABLE_MEMORY_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid memory type. Must be one of: {', '.join(CREATABLE_MEMORY_TYPES)}",
        )

    # Validate and normalize metadata for the memory type
    try:
        validated_metadata = validate_metadata(data.type, data.metadata)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    # Attribution is derived inside MemoryRepository.create from user_id —
    # never from client-supplied text (anti-spoofing: V1/V2).
    effective_user_id = _effective_memory_user_id(user)

    # Detect daemon caller for auto-tagging
    is_daemon = user.is_daemon_service and not user.is_memory_scoped

    if is_daemon:
        # Memories going forward are owned by a real user: an unscoped daemon
        # key attributes its writes to the org's first owner (the daemon works
        # for the owner). There is no org-wide force-share — sharing is the
        # owner's explicit choice.
        first_owner = await get_first_memory_owner(pool, user.organization_id)
        if first_owner is not None:
            effective_user_id = UUID(first_owner["id"])

    effective_shared = data.shared

    # Normalize tags: replace prohibited tags, auto-tag daemon content
    effective_tags = normalize_tags(data.tags, is_daemon=is_daemon)

    try:
        validate_memory_content_quality(
            data.type,
            data.content,
            metadata=validated_metadata,
            tags=effective_tags,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    # Scan content for prompt injection patterns (defense-in-depth)
    injection_matches = scan_content_for_injection(data.content)
    if injection_matches:
        logger.warning(
            "Memory content flagged as suspicious: user=%s, patterns=%s",
            user.id,
            injection_matches,
        )
        if "suspicious_content" not in effective_tags:
            effective_tags.append("suspicious_content")

    try:
        result = await repo.create(
            # Stored attribution is derived from effective_user_id.
            username=None,
            type=data.type,
            content=data.content,
            tags=effective_tags,
            importance=data.importance,
            related_memory_ids=data.related_memory_ids,
            metadata=validated_metadata,
            user_id=effective_user_id,
            organization_id=user.organization_id,
            shared=effective_shared,
            daemon_reader_id=user.id if is_daemon else None,
        )
    except DuplicateTechnicalMemoryError as e:
        _raise_duplicate_technical_memory(e)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    logger.info(
        "Memory created: id=%s, type=%s, user=%s",
        result["id"],
        data.type,
        effective_user_id,
    )
    await audit_repo.log(
        memory_id=result["id"],
        action_type="create",
        user_id=effective_user_id,
        organization_id=user.organization_id,
        new_values={
            "username": result["username"],
            "type": data.type,
            "content": data.content,
            "tags": data.tags,
            "importance": data.importance,
            "metadata": data.metadata,
        },
        context=user.get_audit_context(),
    )

    return _memory_to_response(result)


# Tag routes - MUST be defined before /{memory_id} routes to avoid path conflicts
@router.get(
    "/tags/list",
    response_model=TagListResponse,
)
async def list_tags(
    user: AuthenticatedUser,
    username: str | None = None,
    type: str | None = None,
    limit: int = 50,
) -> TagListResponse:
    """Get existing tags with usage counts."""
    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory_access = MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        is_admin=_memory_admin_override(user),
    )

    result = await memory_access.get_existing_tags(
        user_id=_effective_memory_user_id(user),
        username=username,
        type=type,
        limit=min(limit, 100),
        requesting_user_id=_effective_memory_user_id(user),
        requesting_org_id=user.organization_id,
        memory_scope=user.memory_scope,
    )

    return TagListResponse(
        tags=[TagCount(tag=t["tag"], count=t["count"]) for t in result],
        total_count=len(result),
    )


@router.get(
    "/tags/suggest",
    response_model=TagSuggestionsResponse,
)
async def suggest_tags(
    query: str,
    user: AuthenticatedUser,
    username: str | None = None,
    limit: int = 10,
) -> TagSuggestionsResponse:
    """Get tag suggestions based on fuzzy matching."""
    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory_access = MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        is_admin=_memory_admin_override(user),
    )

    result = await memory_access.get_tag_suggestions(
        user_id=_effective_memory_user_id(user),
        query=query,
        username=username,
        limit=min(limit, 25),
        requesting_user_id=_effective_memory_user_id(user),
        requesting_org_id=user.organization_id,
        memory_scope=user.memory_scope,
    )

    return TagSuggestionsResponse(
        suggestions=[
            TagSuggestion(tag=s["tag"], count=s["count"], similarity=s["similarity"])
            for s in result
        ],
        query=query,
    )


# Memory by ID routes - after tag routes
@router.get(
    "/{memory_id}",
    response_model=MemoryResponse,
    responses={404: {"model": ErrorResponse}},
)
async def get_memory(
    memory_id: UUID,
    user: AuthenticatedUser,
) -> MemoryResponse:
    """Get a memory by ID."""
    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory_access = MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        is_admin=_memory_admin_override(user),
    )
    access_repo = AccessRepository(pool)

    # Use access-controlled get
    result = await memory_access.get_accessible(
        memory_id=memory_id,
        user_id=_effective_memory_user_id(user),
        organization_id=user.organization_id,
        memory_scope=user.memory_scope,
        is_admin=_memory_admin_override(user),
    )

    if result is None:
        # Check if admin can see it
        if user.has_permission(Permission.MEMORY_READ_ALL) and not user.is_memory_scoped:
            result = await repo.get(memory_id, organization_id=user.organization_id, user_id=user.id)
            if result and result.get("organization_id") == user.organization_id:
                result = await memory_access.filter_memory(result, _effective_memory_user_id(user))
            else:
                result = None

    if result is None or result.get("_access_denied"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found or not accessible",
        )

    # Log access
    await access_repo.log_access(
        memory_id=memory_id,
        access_type="view",
        user_id=_effective_memory_user_id(user),
        organization_id=user.organization_id,
    )

    counts = await access_repo.get_access_counts([memory_id])
    result["access_count"] = counts.get(memory_id, 0)

    return _memory_to_response(result)


@router.patch(
    "/{memory_id}",
    response_model=MemoryResponse,
    responses={404: {"model": ErrorResponse}},
)
async def update_memory(
    memory_id: UUID,
    data: MemoryUpdate,
    user: AuthenticatedUser,
) -> MemoryResponse:
    """Update a memory."""
    user.require_permission(Permission.MEMORY_UPDATE_OWN)

    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory_access = MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        is_admin=_memory_admin_override(user),
    )
    audit_repo = AuditRepository(pool)

    # Get the memory first to check ownership - use get_accessible to prevent leaking existence
    existing = await memory_access.get_accessible(
        memory_id=memory_id,
        user_id=_effective_memory_user_id(user),
        organization_id=user.organization_id,
        memory_scope=user.memory_scope,
        is_admin=_memory_admin_override(user),
    )
    if existing is None or existing.get("_access_denied"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found",
        )

    # Owners can update their own memories. Organization admins and owners can
    # also maintain daemon-authored memories, including scoped daemon output.
    effective_user_id = _effective_memory_user_id(user)
    can_edit_daemon_memory = (
        _memory_admin_override(user) and await repo.is_daemon_authored(existing)
    )
    if existing.get("user_id") != effective_user_id and not can_edit_daemon_memory:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You cannot update this memory",
        )

    if existing["type"] == "goal" and data.metadata is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Goal metadata cannot be updated through update_memory. "
                "Use PATCH /api/memories/{memory_id}/milestones/{milestone_index} "
                "to update one goal milestone."
            ),
        )

    # Validate metadata if provided
    validated_metadata = data.metadata
    if data.metadata is not None:
        metadata_for_validation = data.metadata
        if existing["type"] == "goal":
            metadata_for_validation = {
                **(existing.get("metadata") or {}),
                **data.metadata,
            }
        try:
            validated_metadata = validate_metadata(
                existing["type"], metadata_for_validation
            )
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        try:
            validated_metadata = repo.normalize_metadata_for_storage(
                existing["type"], validated_metadata
            )
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            ) from e
        duplicate = await repo.find_duplicate_technical_file_memory(
            metadata=validated_metadata,
            requesting_user_id=effective_user_id,
            requesting_org_id=user.organization_id,
            memory_scope=user.memory_scope,
            exclude_id=memory_id,
        )
        if duplicate is not None:
            scope = repo._technical_file_scope(validated_metadata)
            if scope is not None:
                _raise_duplicate_technical_memory(
                    DuplicateTechnicalMemoryError(
                        existing_memory=duplicate,
                        repo=scope["repo"],
                        filename=scope["filename"],
                    )
                )

    try:
        validate_memory_content_quality(
            existing["type"],
            data.content if data.content is not None else existing["content"],
            metadata=validated_metadata if data.metadata is not None else existing.get("metadata"),
            tags=data.tags if data.tags is not None else existing.get("tags"),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    try:
        result = await repo.update(
            memory_id=memory_id,
            content=data.content,
            tags=data.tags,
            importance=data.importance,
            related_memory_ids=data.related_memory_ids,
            metadata=validated_metadata,
            organization_id=user.organization_id,
            user_id=effective_user_id,
        )
    except MemoryContentTooLargeError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found",
        )

    # Build audit log
    changed_fields = []
    old_values = {}
    new_values = {}

    if data.content is not None and existing["content"] != data.content:
        changed_fields.append("content")
        old_values["content"] = existing["content"]
        new_values["content"] = data.content

    if data.tags is not None and existing["tags"] != data.tags:
        changed_fields.append("tags")
        old_values["tags"] = existing["tags"]
        new_values["tags"] = data.tags

    if data.importance is not None and existing["importance"] != data.importance:
        changed_fields.append("importance")
        old_values["importance"] = existing["importance"]
        new_values["importance"] = data.importance

    if data.metadata is not None and existing["metadata"] != validated_metadata:
        changed_fields.append("metadata")
        old_values["metadata"] = existing["metadata"]
        new_values["metadata"] = validated_metadata

    if changed_fields:
        await audit_repo.log(
            memory_id=memory_id,
            action_type="update",
            user_id=effective_user_id,
            organization_id=user.organization_id,
            changed_fields=changed_fields,
            old_values=old_values,
            new_values=new_values,
            context=user.get_audit_context(),
        )

    return _memory_to_response(result)


@router.patch(
    "/{memory_id}/milestones/{milestone_index}",
    response_model=MemoryResponse,
    responses={404: {"model": ErrorResponse}},
)
async def update_goal_milestone(
    memory_id: UUID,
    milestone_index: int,
    data: GoalMilestoneUpdate,
    user: AuthenticatedUser,
) -> MemoryResponse:
    """Update one goal milestone while preserving all other goal metadata."""
    user.require_permission(Permission.MEMORY_UPDATE_OWN)

    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory_access = MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        is_admin=_memory_admin_override(user),
    )
    audit_repo = AuditRepository(pool)
    effective_user_id = _effective_memory_user_id(user)
    existing = await memory_access.get_accessible(
        memory_id=memory_id,
        user_id=effective_user_id,
        organization_id=user.organization_id,
        memory_scope=user.memory_scope,
        is_admin=_memory_admin_override(user),
    )
    if existing is None or existing.get("_access_denied"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    can_edit_daemon_memory = (
        _memory_admin_override(user) and await repo.is_daemon_authored(existing)
    )
    if existing.get("user_id") != effective_user_id and not can_edit_daemon_memory:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You cannot update this memory",
        )

    try:
        result = await repo.update_goal_milestone(
            memory_id,
            milestone_index,
            data.status.value,
            data.expected_version,
            org_id=str(user.organization_id),
        )
    except VersionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")

    await audit_repo.log(
        memory_id=memory_id,
        action_type="update",
        user_id=effective_user_id,
        organization_id=user.organization_id,
        changed_fields=["metadata"],
        old_values={"metadata": existing["metadata"]},
        new_values={"metadata": result["metadata"]},
        context=user.get_audit_context(),
        notes=f"Bounded goal milestone update: {milestone_index} → {data.status.value}",
        version=result["version"],
        snapshot={
            "content": result["content"],
            "tags": result["tags"],
            "importance": result["importance"],
            "metadata": result["metadata"],
            "related_memory_ids": [
                str(uid) for uid in result.get("related_memory_ids", [])
            ],
        },
    )
    return _memory_to_response(result)


@router.delete(
    "/{memory_id}",
    response_model=SuccessResponse,
    responses={404: {"model": ErrorResponse}},
)
async def delete_memory(
    memory_id: UUID,
    user: AuthenticatedUser,
) -> SuccessResponse:
    """Delete a memory (soft delete)."""
    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory_access = MemoryAccessService(
        repo,
        GitHubRepoAccessService(pool),
        is_admin=_memory_admin_override(user),
    )
    audit_repo = AuditRepository(pool)

    # Get memory first - use get_accessible to prevent leaking existence of other org's memories
    existing = await memory_access.get_accessible(
        memory_id=memory_id,
        user_id=_effective_memory_user_id(user),
        organization_id=user.organization_id,
        memory_scope=user.memory_scope,
        is_admin=_memory_admin_override(user),
    )
    if existing is None or existing.get("_access_denied"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found",
        )

    # Individual memories cannot be deleted via API - they are deleted when users are removed
    if existing.get("type") == "individual":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Individual memories cannot be deleted directly."
                " They are automatically deleted when users are"
                " removed from the system."
            ),
        )

    # Check permissions
    effective_user_id = _effective_memory_user_id(user)
    is_owner = existing.get("user_id") == effective_user_id
    can_delete_any = user.has_permission(Permission.MEMORY_DELETE_ANY) and not user.is_memory_scoped
    same_org = existing.get("organization_id") == user.organization_id

    if not is_owner and not (can_delete_any and same_org):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete your own memories",
        )

    success = await repo.delete(memory_id, organization_id=user.organization_id, user_id=user.id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found",
        )

    # Log deletion
    await audit_repo.log(
        memory_id=memory_id,
        action_type="delete",
        user_id=effective_user_id,
        organization_id=user.organization_id,
        old_values={
            "content": existing["content"],
            "tags": existing["tags"],
            "importance": existing["importance"],
        },
        context=user.get_audit_context(),
    )

    return SuccessResponse(success=True, message=f"Memory {memory_id} deleted")


@router.get(
    "/{memory_id}/access",
    response_model=MemoryAccessGrantListResponse,
    responses={404: {"model": ErrorResponse}},
)
async def list_memory_access(
    memory_id: UUID,
    user: AuthenticatedUser,
) -> MemoryAccessGrantListResponse:
    """List the read grants configured for a memory."""
    user.require_permission(Permission.MEMORY_SHARE)
    pool = await get_pool()
    repo = MemoryRepository(pool)
    memory = await _get_access_managed_memory(repo, memory_id, user)
    grants = await repo.list_access_grants(memory_id, memory["organization_id"])
    return MemoryAccessGrantListResponse(
        grants=[MemoryAccessGrantResponse(**grant) for grant in grants]
    )


@router.post(
    "/{memory_id}/access",
    response_model=MemoryAccessGrantResponse,
    status_code=status.HTTP_201_CREATED,
    responses={404: {"model": ErrorResponse}},
)
async def grant_memory_access(
    memory_id: UUID,
    data: MemoryAccessGrantCreate,
    user: AuthenticatedUser,
) -> MemoryAccessGrantResponse:
    """Grant read access to the whole organization, one user, or one group."""
    user.require_permission(Permission.MEMORY_SHARE)
    pool = await get_pool()
    repo = MemoryRepository(pool)
    audit_repo = AuditRepository(pool)
    memory = await _get_access_managed_memory(repo, memory_id, user)

    if data.grantee_type == "organization":
        duplicate = await repo.find_duplicate_technical_file_memory(
            metadata=memory.get("metadata"),
            requesting_user_id=_effective_memory_user_id(user),
            requesting_org_id=user.organization_id,
            exclude_id=memory_id,
        )
        if duplicate is not None:
            scope = repo._technical_file_scope(memory.get("metadata"))
            if scope is not None:
                _raise_duplicate_technical_memory(
                    DuplicateTechnicalMemoryError(
                        existing_memory=duplicate,
                        repo=scope["repo"],
                        filename=scope["filename"],
                    )
                )

    try:
        grant = await repo.grant_access(
            memory_id=memory_id,
            organization_id=memory["organization_id"],
            grantee_type=data.grantee_type,
            grantee_id=data.grantee_id,
            created_by=_effective_memory_user_id(user),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    await audit_repo.log(
        memory_id=memory_id,
        action_type="grant_access",
        user_id=_effective_memory_user_id(user),
        organization_id=user.organization_id,
        changed_fields=["access"],
        new_values={
            "grantee_type": data.grantee_type,
            "grantee_id": str(data.grantee_id) if data.grantee_id else None,
        },
        context=user.get_audit_context(),
    )
    return MemoryAccessGrantResponse(**grant)


@router.post(
    "/{memory_id}/access/revoke",
    response_model=SuccessResponse,
    responses={404: {"model": ErrorResponse}},
)
async def revoke_memory_access(
    memory_id: UUID,
    data: MemoryAccessGrantRevoke,
    user: AuthenticatedUser,
) -> SuccessResponse:
    """Revoke one organization, user, or group read grant."""
    user.require_permission(Permission.MEMORY_SHARE)
    pool = await get_pool()
    repo = MemoryRepository(pool)
    audit_repo = AuditRepository(pool)
    memory = await _get_access_managed_memory(repo, memory_id, user)

    try:
        revoked = await repo.revoke_access(
            memory_id=memory_id,
            organization_id=memory["organization_id"],
            grantee_type=data.grantee_type,
            grantee_id=data.grantee_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if not revoked:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Access grant not found")

    await audit_repo.log(
        memory_id=memory_id,
        action_type="revoke_access",
        user_id=_effective_memory_user_id(user),
        organization_id=user.organization_id,
        changed_fields=["access"],
        old_values={
            "grantee_type": data.grantee_type,
            "grantee_id": str(data.grantee_id) if data.grantee_id else None,
        },
        context=user.get_audit_context(),
    )
    return SuccessResponse(success=True, message="Memory access grant revoked")


@router.post(
    "/{memory_id}/share",
    response_model=MemoryResponse,
    responses={404: {"model": ErrorResponse}},
)
async def share_memory(
    memory_id: UUID,
    user: AuthenticatedUser,
) -> MemoryResponse:
    """Share a memory with your organization."""
    user.require_permission(Permission.MEMORY_SHARE)

    pool = await get_pool()
    repo = MemoryRepository(pool)
    audit_repo = AuditRepository(pool)

    effective_user_id = _effective_memory_user_id(user)
    existing = await repo.get_accessible(
        memory_id=memory_id,
        user_id=effective_user_id,
        organization_id=user.organization_id,
        memory_scope=user.memory_scope,
    )

    if existing is None or existing.get("user_id") != effective_user_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found or you are not the owner",
        )

    duplicate = await repo.find_duplicate_technical_file_memory(
        metadata=existing.get("metadata"),
        requesting_user_id=effective_user_id,
        requesting_org_id=user.organization_id,
        memory_scope=None,
        exclude_id=memory_id,
    )
    if duplicate is not None:
        scope = repo._technical_file_scope(existing.get("metadata"))
        if scope is not None:
            _raise_duplicate_technical_memory(
                DuplicateTechnicalMemoryError(
                    existing_memory=duplicate,
                    repo=scope["repo"],
                    filename=scope["filename"],
                )
            )

    result = await repo.set_shared(
        memory_id=memory_id,
        user_id=effective_user_id,
        shared=True,
        organization_id=user.organization_id,
    )

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found or you are not the owner",
        )

    await audit_repo.log(
        memory_id=memory_id,
        action_type="share",
        user_id=user.id,
        organization_id=user.organization_id,
        changed_fields=["shared"],
        old_values={"shared": False},
        new_values={"shared": True},
        context=user.get_audit_context(),
    )

    return _memory_to_response(result)


@router.post(
    "/{memory_id}/unshare",
    response_model=MemoryResponse,
    responses={404: {"model": ErrorResponse}},
)
async def unshare_memory(
    memory_id: UUID,
    user: AuthenticatedUser,
) -> MemoryResponse:
    """Unshare a memory from your organization."""
    pool = await get_pool()
    repo = MemoryRepository(pool)
    audit_repo = AuditRepository(pool)

    result = await repo.set_shared(
        memory_id=memory_id,
        user_id=_effective_memory_user_id(user),
        shared=False,
        organization_id=user.organization_id,
    )

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found or you are not the owner",
        )

    await audit_repo.log(
        memory_id=memory_id,
        action_type="unshare",
        user_id=user.id,
        organization_id=user.organization_id,
        changed_fields=["shared"],
        old_values={"shared": True},
        new_values={"shared": False},
        context=user.get_audit_context(),
    )

    return _memory_to_response(result)
