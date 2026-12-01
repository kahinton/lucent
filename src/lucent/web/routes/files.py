"""Web UI routes for user-owned files."""

from math import ceil

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from lucent.api.models import safe_media_type
from lucent.auth_providers import CSRF_COOKIE_NAME
from lucent.db import get_pool
from lucent.db.files import FILES_PAGE_SIZE, MAX_BULK_ARCHIVE_FILES
from lucent.db.projects import ProjectNotFoundError, ProjectRepository
from lucent.storage import UserFileService

from ._shared import _check_csrf, _get_csrf_for_request, get_user_context, templates

router = APIRouter()
ALLOWED_PER_PAGE = {10, 25, 50, 100}
BULK_ARCHIVE_ACTIONS = {"archive", "unarchive"}
BULK_SEEN_ACTIONS = {"seen", "unseen"}


class _BulkArchiveBody(BaseModel):
    ids: list[str] = Field(default_factory=list)
    action: str = Field(..., description="archive or unarchive")


class _BulkSeenBody(BaseModel):
    ids: list[str] = Field(default_factory=list)
    action: str = Field(default="seen", description="seen or unseen")


@router.post("/files/{file_id}/project")
async def move_file_to_project(
    request: Request,
    file_id: str,
    project_id: str = Form(alias="project_id"),
    csrf_token: str = Form(alias="csrf_token"),
):
    await _check_csrf(request, csrf_token)
    user = await get_user_context(request)
    target = project_id or None  # empty select = unfile
    try:
        await ProjectRepository(await get_pool()).set_file_project(
            file_id,
            target,
            org_id=str(user.organization_id),
            user_id=str(user.id),
        )
    except ProjectNotFoundError as exc:
        raise HTTPException(404, "Project not found") from exc
    return RedirectResponse(f"/files/{file_id}", status_code=303)


@router.get("/files", response_class=HTMLResponse)
async def files_list(
    request: Request,
    page: int = 1,
    per_page: int = FILES_PAGE_SIZE,
    show_archived: bool = False,
):
    user = await get_user_context(request)
    # ``page`` is clamped below one; a page past the last one simply yields an
    # empty item list with the real total, never a redirect or an error. The
    # repository clamps the derived offset so a pathological page cannot reach
    # SQL out of bigint range.
    page = max(1, page)
    per_page = per_page if per_page in ALLOWED_PER_PAGE else FILES_PAGE_SIZE
    # ``show_archived`` is a view filter, not a different list: the default view
    # hides archived files and this one shows only them, so the two views never
    # mix rows and one bulk action applies to the whole selection.
    result = await UserFileService(await get_pool()).list(
        str(user.organization_id),
        str(user.id),
        archived_only=show_archived,
        limit=per_page,
        offset=(page - 1) * per_page,
    )
    total_pages = ceil(result["total_count"] / per_page) if result["total_count"] else 1
    return templates.TemplateResponse(
        request,
        "files.html",
        {
            "user": user,
            "files": result["items"],
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "total_count": result["total_count"],
            "archived_count": result["archived_count"],
            "unseen_count": result["unseen_count"],
            "show_archived": show_archived,
            # Double-submit token for the bulk bar, read from the cookie exactly
            # like the handoffs list does for /handoffs/bulk-close.
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
        },
    )


@router.get("/files/{file_id}", response_class=HTMLResponse)
async def file_detail(request: Request, file_id: str):
    user = await get_user_context(request)
    pool = await get_pool()
    service = UserFileService(pool)
    result = await service.read_owned(file_id, str(user.organization_id), str(user.id))
    if not result:
        raise HTTPException(404, "File not found")
    item, content = result
    await service.repository.mark_current_revision_viewed_owned(
        file_id, str(user.organization_id), str(user.id)
    )
    revisions = await service.repository.list_revisions_owned(
        file_id, str(user.organization_id), str(user.id)
    )
    from lucent.db.projects import ProjectRepository

    projects = (await ProjectRepository(pool).list_owned(
        org_id=str(user.organization_id), user_id=str(user.id)
    ))["items"]
    preview = None
    stored_mime_type = safe_media_type(item["mime_type"])
    if stored_mime_type.startswith("text/") or stored_mime_type in {
        "application/json",
        "application/xml",
    }:
        preview = content.decode("utf-8", errors="replace")
    return templates.TemplateResponse(
        request,
        "file_detail.html",
        {
            "user": user,
            "file": item,
            "preview": preview,
            "revisions": revisions,
            "projects": projects,
            "csrf_token": _get_csrf_for_request(request),
        },
    )


@router.get("/files/{file_id}/revisions/{revision_number}/content")
async def file_revision_content(request: Request, file_id: str, revision_number: int):
    user = await get_user_context(request)
    service = UserFileService(await get_pool())
    result = await service.read_revision_owned(
        file_id, revision_number, str(user.organization_id), str(user.id)
    )
    if not result:
        raise HTTPException(404, "File revision not found")
    revision, content = result
    item = await service.get_owned(file_id, str(user.organization_id), str(user.id))
    if not item:
        raise HTTPException(404, "File not found")
    if revision_number == item["current_revision"]:
        await service.repository.mark_current_revision_viewed_owned(
            file_id, str(user.organization_id), str(user.id)
        )
    return Response(
        content=content,
        media_type=safe_media_type(item["mime_type"]),
        headers={
            "Content-Disposition": (
                f'attachment; filename="revision-{revision_number}-{item["filename"]}"'
            ),
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/files/{file_id}/content")
async def file_content(request: Request, file_id: str, download: bool = False):
    user = await get_user_context(request)
    result = await UserFileService(await get_pool()).read_owned(
        file_id, str(user.organization_id), str(user.id)
    )
    if not result:
        raise HTTPException(404, "File not found")
    item, content = result
    await UserFileService(await get_pool()).repository.mark_current_revision_viewed_owned(
        file_id, str(user.organization_id), str(user.id)
    )
    media_type = safe_media_type(item["mime_type"])
    active_content = media_type in {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
    }
    disposition = "attachment" if download or active_content else "inline"
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{item["filename"]}"',
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/files/bulk-archive")
async def files_bulk_archive(request: Request, body: _BulkArchiveBody):
    """Archive or unarchive many files for the current user, per-item outcomes.

    Mirrors ``/handoffs/bulk-close``: a session-cookie JSON route with the CSRF
    token in ``X-CSRF-Token``. Every item is scoped to the effective user, so a
    cross-user id is reported ``not_found`` exactly like an id that does not
    exist. Archiving is non-destructive; deletion remains a separate route.
    """
    token = (
        request.headers.get("X-CSRF-Token")
        or request.headers.get("X-CSRFToken")
        or ""
    )
    await _check_csrf(request, form_token=token)
    user = await get_user_context(request)
    if not user.organization_id:
        return JSONResponse({"detail": "Organization context required"}, status_code=400)
    if body.action not in BULK_ARCHIVE_ACTIONS:
        return JSONResponse(
            {"detail": "action must be 'archive' or 'unarchive'"}, status_code=422
        )
    if not body.ids:
        return JSONResponse({"detail": "At least one file id is required"}, status_code=400)
    if len(body.ids) > MAX_BULK_ARCHIVE_FILES:
        return JSONResponse(
            {
                "detail": (
                    f"At most {MAX_BULK_ARCHIVE_FILES} files can be archived at once"
                )
            },
            status_code=400,
        )

    service = UserFileService(await get_pool())
    try:
        if body.action == "archive":
            return await service.archive(
                body.ids, org_id=str(user.organization_id), user_id=str(user.id)
            )
        return await service.unarchive(
            body.ids, org_id=str(user.organization_id), user_id=str(user.id)
        )
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)


@router.post("/files/bulk-seen")
async def files_bulk_seen(request: Request, body: _BulkSeenBody):
    """Mark many files seen, or undo with ``action='unseen'``.

    Mirrors ``/files/bulk-archive``: a session-cookie JSON route with the CSRF
    token in ``X-CSRF-Token``. One handler serves both directions so the undo
    path cannot drift from the forward one. Every item is scoped to the
    effective user, so a cross-user id is reported ``not_found`` exactly like
    an id that does not exist. The response carries the refreshed unseen count
    so the client can update the badge without a second round-trip.
    """
    token = (
        request.headers.get("X-CSRF-Token")
        or request.headers.get("X-CSRFToken")
        or ""
    )
    await _check_csrf(request, form_token=token)
    user = await get_user_context(request)
    if not user.organization_id:
        return JSONResponse({"detail": "Organization context required"}, status_code=400)
    # Reject an unknown action before touching the database: a bad request
    # must never write. ``seen`` is the forward direction, ``unseen`` the undo.
    if body.action not in BULK_SEEN_ACTIONS:
        return JSONResponse(
            {"detail": "action must be 'seen' or 'unseen'"}, status_code=400
        )
    if not body.ids:
        return JSONResponse({"detail": "At least one file id is required"}, status_code=400)
    if len(body.ids) > MAX_BULK_ARCHIVE_FILES:
        return JSONResponse(
            {
                "detail": (
                    f"At most {MAX_BULK_ARCHIVE_FILES} files can be marked at once"
                )
            },
            status_code=400,
        )
    # Collapse exact duplicates while preserving first-seen order, so a client
    # retry after a timeout cannot inflate the per-item report.
    unique_ids = list(dict.fromkeys(body.ids))

    service = UserFileService(await get_pool())
    org_id = str(user.organization_id)
    user_id = str(user.id)
    try:
        if body.action == "seen":
            result = await service.mark_seen(
                unique_ids, org_id=org_id, user_id=user_id
            )
        else:
            result = await service.mark_unseen(
                unique_ids, org_id=org_id, user_id=user_id
            )
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    result["unseen_count"] = await service.count_unseen(org_id, user_id)
    return result


@router.post("/files/bulk-seen-all")
async def files_bulk_seen_all(request: Request):
    """Mark every unseen file in the account seen, in one statement.

    This is the whole-set counterpart to ``/files/bulk-seen`` and is
    deliberately not id-based: the scope is the fixed ``(organization_id,
    user_id)`` predicate inside the UPDATE, so a request cannot widen it to
    another owner's rows, archived rows, or soft-deleted rows. It is
    idempotent (already-seen rows are excluded by the predicate) and returns
    the affected count plus the refreshed global unseen count for the badge.
    """
    token = (
        request.headers.get("X-CSRF-Token")
        or request.headers.get("X-CSRFToken")
        or ""
    )
    await _check_csrf(request, form_token=token)
    user = await get_user_context(request)
    if not user.organization_id:
        return JSONResponse({"detail": "Organization context required"}, status_code=400)

    service = UserFileService(await get_pool())
    org_id = str(user.organization_id)
    user_id = str(user.id)
    result = await service.mark_all_seen(org_id=org_id, user_id=user_id)
    result["unseen_count"] = await service.count_unseen(org_id, user_id)
    return result


@router.post("/files/{file_id}/delete")
async def delete_file(
    request: Request,
    file_id: str,
    csrf_token: str = Form(alias="csrf_token"),
):
    await _check_csrf(request, csrf_token)
    user = await get_user_context(request)
    deleted = await UserFileService(await get_pool()).delete_owned(
        file_id, str(user.organization_id), str(user.id)
    )
    if not deleted:
        raise HTTPException(404, "File not found")
    return RedirectResponse("/files", status_code=303)
