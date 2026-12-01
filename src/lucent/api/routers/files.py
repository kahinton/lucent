"""API endpoints for user-owned files."""

from __future__ import annotations

import base64
import binascii
from math import ceil
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from lucent.api.deps import AuthenticatedUser, get_pool
from lucent.api.models import normalize_mime_type, safe_media_type
from lucent.db.files import FILES_PAGE_SIZE
from lucent.storage import UserFileService

router = APIRouter(prefix="/files", tags=["files"])


class UserFileCreate(BaseModel):
    filename: str = Field(..., min_length=1, max_length=512)
    content: str
    content_encoding: str = Field(default="utf-8", pattern=r"^(utf-8|base64)$")
    display_name: str | None = Field(default=None, max_length=256)
    mime_type: str | None = Field(default=None, max_length=128)
    request_id: UUID | None = None
    task_id: UUID | None = None
    metadata: dict = Field(default_factory=dict)
    is_primary: bool = False

    @field_validator("mime_type")
    @classmethod
    def _validate_mime_type(cls, value: str | None) -> str | None:
        # An empty/whitespace value means "infer from the filename" (the
        # service already treats it as absent).
        if value is None or not value.strip():
            return None
        return normalize_mime_type(value)


class UserFileUpdate(BaseModel):
    content: str
    content_encoding: str = Field(default="utf-8", pattern=r"^(utf-8|base64)$")
    change_summary: str | None = Field(default=None, max_length=500)


def _owner_id(user: AuthenticatedUser) -> str:
    return str(user.effective_memory_user_id)


async def _get_owned_file_or_error(
    service: UserFileService, file_reference: str, user: AuthenticatedUser
) -> dict:
    try:
        item = await service.get_owned(
            file_reference, str(user.organization_id), _owner_id(user)
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not item:
        raise HTTPException(404, "File not found")
    return item


def _decode_content(content: str, encoding: str) -> bytes:
    try:
        return (
            base64.b64decode(content, validate=True)
            if encoding == "base64"
            else content.encode("utf-8")
        )
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(422, "Invalid base64 content") from exc


@router.post("")
async def create_file(
    body: UserFileCreate,
    user: AuthenticatedUser,
    pool=Depends(get_pool),
):
    content = _decode_content(body.content, body.content_encoding)

    try:
        return await UserFileService(pool).create(
            org_id=str(user.organization_id),
            user_id=_owner_id(user),
            created_by=str(user.id),
            filename=body.filename,
            content=content,
            display_name=body.display_name,
            mime_type=body.mime_type,
            request_id=str(body.request_id) if body.request_id else None,
            task_id=str(body.task_id) if body.task_id else None,
            metadata=body.metadata,
            is_primary=body.is_primary,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("")
async def list_files(
    user: AuthenticatedUser,
    limit: int = FILES_PAGE_SIZE,
    offset: int = 0,
    include_archived: bool = False,
    pool=Depends(get_pool),
):
    # The repository applies the same clamping to the one list path, so a
    # caller cannot widen the page or pass a negative offset through to SQL.
    result = await UserFileService(pool).repository.list_owned(
        str(user.organization_id),
        _owner_id(user),
        limit=limit,
        offset=offset,
        include_archived=include_archived,
    )
    # Additive pagination metadata; every pre-existing field stays intact.
    page_size = result["limit"]
    result["page"] = result["offset"] // page_size + 1
    result["page_size"] = page_size
    result["page_count"] = (
        ceil(result["total_count"] / page_size) if result["total_count"] else 1
    )
    return result


@router.get("/{file_id}")
async def get_file(file_id: str, user: AuthenticatedUser, pool=Depends(get_pool)):
    return await _get_owned_file_or_error(UserFileService(pool), file_id, user)


@router.patch("/{file_id}")
async def update_file(
    file_id: str,
    body: UserFileUpdate,
    user: AuthenticatedUser,
    pool=Depends(get_pool),
):
    try:
        return await UserFileService(pool).update(
            file_id=str(file_id),
            org_id=str(user.organization_id),
            user_id=_owner_id(user),
            edited_by=str(user.id),
            content=_decode_content(body.content, body.content_encoding),
            change_summary=body.change_summary,
        )
    except ValueError as exc:
        if str(exc) == "File not found":
            raise HTTPException(404, "File not found") from exc
        if str(exc).startswith("Multiple owned files"):
            raise HTTPException(409, str(exc)) from exc
        raise HTTPException(422, str(exc)) from exc


@router.get("/{file_id}/revisions")
async def list_file_revisions(
    file_id: str, user: AuthenticatedUser, pool=Depends(get_pool)
):
    service = UserFileService(pool)
    item = await _get_owned_file_or_error(service, file_id, user)
    revisions = await service.repository.list_revisions_owned(
        str(item["id"]), str(user.organization_id), _owner_id(user)
    )
    if not revisions:
        raise HTTPException(404, "File not found")
    return {"items": revisions, "total_count": len(revisions)}


@router.get("/{file_id}/revisions/{revision_number}/content")
async def get_file_revision_content(
    file_id: str,
    revision_number: int,
    user: AuthenticatedUser,
    pool=Depends(get_pool),
):
    service = UserFileService(pool)
    try:
        result = await service.read_revision_owned(
            file_id, revision_number, str(user.organization_id), _owner_id(user)
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not result:
        raise HTTPException(404, "File revision not found")
    revision, content = result
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": (
                f'attachment; filename="revision-{revision["revision_number"]}"'
            ),
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{file_id}/content")
async def get_file_content(
    file_id: str, user: AuthenticatedUser, pool=Depends(get_pool)
):
    service = UserFileService(pool)
    try:
        result = await service.read_owned(
            file_id, str(user.organization_id), _owner_id(user)
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not result:
        raise HTTPException(404, "File not found")
    item, content = result
    await service.repository.mark_current_revision_viewed_owned(
        str(item["id"]), str(user.organization_id), _owner_id(user)
    )
    # Never pass a stored, user-supplied value straight into a response header:
    # legacy rows may predate validation. safe_media_type falls back to
    # application/octet-stream for an invalid value.
    media_type = safe_media_type(item["mime_type"])
    active_content = media_type in {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
    }
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{item["filename"]}"'
                if active_content
                else f'inline; filename="{item["filename"]}"'
            ),
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/{file_id}", status_code=204)
async def delete_file(file_id: str, user: AuthenticatedUser, pool=Depends(get_pool)):
    try:
        deleted = await UserFileService(pool).delete_owned(
            file_id, str(user.organization_id), _owner_id(user)
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "File not found")
    return Response(status_code=204)
