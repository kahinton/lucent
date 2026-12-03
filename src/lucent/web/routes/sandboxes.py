"""Sandbox management routes."""

import os
import re
from math import ceil
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from lucent.auth_providers import CSRF_COOKIE_NAME
from lucent.db import get_pool
from lucent.db.groups import GroupRepository
from lucent.db.user import UserRepository
from lucent.logging import get_logger
from lucent.rbac import is_admin_role
from lucent.sandbox.models import validate_extra_hosts
from lucent.secrets import SecretRegistry, resolve_env_vars

from ._shared import _check_csrf, _parse_env_vars, get_user_context, templates

logger = get_logger("web.routes.sandboxes")

router = APIRouter()

ALLOWED_PER_PAGE = {10, 25, 50, 100}
_VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _parse_docker_bind_mounts(value: str) -> list[dict[str, str | bool]]:
    mounts: list[dict[str, str | bool]] = []
    for line in value.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.rsplit(":", 2)
        if len(parts) < 2:
            raise HTTPException(422, "Volume mounts must use source:target[:ro] format")
        source, target = parts[0].strip(), parts[1].strip()
        read_only = len(parts) == 3 and parts[2].strip().lower() == "ro"
        if len(parts) == 3 and parts[2].strip().lower() not in ("ro", "rw"):
            raise HTTPException(422, "Volume mount mode must be ro or rw")
        if not source or (not source.startswith("/") and not _VOLUME_NAME_RE.fullmatch(source)):
            raise HTTPException(422, "Volume mount source must be an absolute path or volume name")
        if not target.startswith("/"):
            raise HTTPException(422, "Volume mount target must be an absolute path")
        if target == "/workspace" or target.startswith("/workspace/"):
            raise HTTPException(422, "Volume mounts cannot replace the managed /workspace volume")
        mounts.append({"source": source, "target": target, "read_only": read_only})
    return mounts


def _parse_extra_hosts(value: str) -> dict[str, str]:
    hosts: dict[str, str] = {}
    for line in value.splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" not in line:
            raise HTTPException(422, "Extra hosts must use hostname=IP or hostname=host-gateway format")
        hostname, destination = (part.strip() for part in line.split("=", 1))
        hosts[hostname] = destination
    try:
        return validate_extra_hosts(hosts)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


async def _get_user_groups(pool, user_id: str, org_id: str) -> list[dict]:
    from lucent.db.groups import GroupRepository

    repo = GroupRepository(pool)
    return await repo.get_user_groups(user_id, org_id)


async def _resolve_owner_maps(user_id: str, org_id: str, pool, items: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    user_ids = {
        str(user_id)
        for item in items
        for user_id in (
            item.get("owner_user_id"),
            item.get("proposed_by"),
            item.get("reviewed_by"),
        )
        if user_id
    }
    group_ids = {str(item.get("owner_group_id")) for item in items if item.get("owner_group_id")}
    user_map: dict[str, str] = {}
    group_map: dict[str, str] = {}
    if not user_ids and not group_ids:
        return user_map, group_map

    if user_ids:
        user_map = await UserRepository(pool).get_display_names_by_ids(
            [UUID(uid) for uid in user_ids],
            organization_id=org_id,
        )
    if group_ids:
        group_map = await GroupRepository(pool).get_names_by_ids(
            [UUID(gid) for gid in group_ids],
            organization_id=org_id,
        )
    return user_map, group_map


def _attach_owner_names(
    items: list[dict], user_map: dict[str, str], group_map: dict[str, str]
) -> list[dict]:
    enriched: list[dict] = []
    for item in items:
        d = dict(item)
        owner_user_id = str(d.get("owner_user_id")) if d.get("owner_user_id") else None
        owner_group_id = str(d.get("owner_group_id")) if d.get("owner_group_id") else None
        d["owner_user_name"] = user_map.get(owner_user_id) if owner_user_id else None
        d["owner_group_name"] = group_map.get(owner_group_id) if owner_group_id else None
        proposed_by = str(d.get("proposed_by")) if d.get("proposed_by") else None
        reviewed_by = str(d.get("reviewed_by")) if d.get("reviewed_by") else None
        d["proposed_by_name"] = user_map.get(proposed_by) if proposed_by else None
        d["reviewed_by_name"] = user_map.get(reviewed_by) if reviewed_by else None
        enriched.append(d)
    return enriched


async def _resolve_owner_scope(form_data, user, pool) -> tuple[str | None, str | None]:
    owner_scope = str(form_data.get("owner_scope", "me")).strip()
    if not owner_scope or owner_scope == "me":
        return str(user.id), None
    if owner_scope.startswith("group:"):
        group_id = owner_scope.replace("group:", "", 1).strip()
        user_groups = await _get_user_groups(pool, str(user.id), str(user.organization_id))
        allowed_group_ids = {str(group["id"]) for group in user_groups}
        if group_id not in allowed_group_ids:
            raise HTTPException(status_code=403, detail="Permission denied")
        return None, group_id
    return str(user.id), None


def _require_admin_or_owner(user) -> None:
    """Raise 403 if user is not admin or owner."""
    role_value = user.role if isinstance(user.role, str) else user.role.value
    if not is_admin_role(role_value):
        raise HTTPException(status_code=403, detail="Permission denied")


def _require_owner(user) -> None:
    """Raise 403 if user is not an organization owner.

    Remote registration is an owner-level trust decision: a remote executes
    arbitrary work descriptions on infrastructure Lucent does not control.
    """
    role_value = user.role if isinstance(user.role, str) else user.role.value
    if role_value != "owner":
        raise HTTPException(status_code=403, detail="Owner permission required")


def _require_org_membership(user) -> None:
    """Raise 403 if user has no organization membership."""
    if not user.organization_id:
        raise HTTPException(status_code=403, detail="Organization membership required")


# =============================================================================
# Sandboxes
# =============================================================================


@router.get("/sandboxes", response_class=HTMLResponse)
async def sandboxes_page(
    request: Request,
    tab: str | None = Query(default=None),
    show: str | None = Query(default=None),
    page: int = 1,
    per_page: int = 25,
):
    """Sandbox templates and instances."""
    user = await get_user_context(request)
    org_id = str(user.organization_id) if user.organization_id else None

    page = max(1, page)
    per_page = per_page if per_page in ALLOWED_PER_PAGE else 25
    offset = (page - 1) * per_page
    active_tab = tab or "templates"

    # Always load templates (needed for both tabs and launch modal)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    role_value = user.role if isinstance(user.role, str) else user.role.value
    total_count = 0
    try:
        if org_id:
            if is_admin_role(role_value):
                # Management view: admins/owners see every org template.
                tpl_repo = SandboxTemplateRepository(pool)
                limit = per_page if active_tab == "templates" else 1000
                tpl_result = await tpl_repo.list_accessible_by(
                    str(user.id),
                    org_id,
                    limit=limit,
                    offset=offset if active_tab == "templates" else 0,
                    user_role=role_value,
                )
            else:
                # Usage view: members see only templates cleared for their
                # use (built-in org grants, ownership, group grants).
                from lucent.db.sandbox_template import get_authorized_templates_pool

                tpl_pool = await get_authorized_templates_pool(
                    pool, {"id": str(user.id), "organization_id": str(org_id)}
                )
                tpl_repo = SandboxTemplateRepository(tpl_pool)
                limit = per_page if active_tab == "templates" else 1000
                tpl_result = await tpl_repo.list_templates_accessible_by(
                    str(user.id),
                    org_id,
                    limit=limit,
                    offset=offset if active_tab == "templates" else 0,
                )
            template_list = tpl_result["items"]
            if active_tab == "templates":
                total_count = tpl_result["total_count"]
        else:
            template_list = []
    except Exception:
        logger.debug("Failed to load sandbox templates", exc_info=True)
        template_list = []
    owner_groups = (
        await _get_user_groups(pool, str(user.id), org_id) if org_id else []
    )
    user_map, group_map = await _resolve_owner_maps(str(user.id), org_id, pool, template_list)
    template_list = _attach_owner_names(template_list, user_map, group_map)

    # Load instances only when on instances tab. Admins/owners manage every
    # org sandbox; members see only theirs (clearance-driven, "only yours").
    sandbox_list = []
    if active_tab == "instances" and org_id:
        from lucent.sandbox.manager import get_sandbox_manager

        manager = get_sandbox_manager()
        try:
            if is_admin_role(role_value):
                if show == "active":
                    sb_result = await manager.list_active(
                        org_id, limit=per_page, offset=offset
                    )
                else:
                    sb_result = await manager.list_all(org_id, limit=per_page, offset=offset)
                sandbox_list = sb_result["items"]
                total_count = sb_result["total_count"]
            else:
                from lucent.db.sandbox import (
                    SandboxRepository,
                    get_authorized_sandboxes_pool,
                )

                sb_pool = await get_authorized_sandboxes_pool(
                    pool,
                    {"id": str(user.id), "organization_id": str(org_id)},
                )
                sb_repo = SandboxRepository(sb_pool)
                sb_result = await sb_repo.list_sandboxes_accessible_by(
                    str(user.id),
                    str(org_id),
                    limit=per_page,
                    offset=offset,
                )
                sandbox_list = sb_result["items"]
                total_count = sb_result["total_count"]
        except Exception:
            logger.debug("Failed to load sandbox list", exc_info=True)
            sandbox_list = []

        # Enrich with template name
        tpl_names = {str(t["id"]): t["name"] for t in template_list}
        for sb in sandbox_list:
            sb["template_name"] = tpl_names.get(str(sb.get("template_id", "")))

    total_pages = ceil(total_count / per_page) if total_count > 0 else 1
    page = min(page, total_pages)

    # Remotes tab (Agent Control Protocol): owner/admin only. A remote can run
    # arbitrary work, so the list is not exposed to members.
    remote_list: list[dict] = []
    remote_token: str | None = None
    if active_tab == "remotes" and org_id and is_admin_role(role_value):
        from lucent.db.remotes import RemoteRepository

        try:
            remote_repo = RemoteRepository(pool)
            remote_list = await remote_repo.list(org_id)
            for item in remote_list:
                item["token_info"] = await remote_repo.get_key_expiry_info(
                    str(item["id"]), org_id
                )
        except Exception:
            logger.debug("Failed to load remotes", exc_info=True)
            remote_list = []
        # A freshly issued token is handed back exactly once, via the create
        # POST redirect, never on a plain GET.
        remote_token = request.query_params.get("new_token")

    return templates.TemplateResponse(
        request,
        "sandboxes.html",
        {
            "tab": active_tab,
            "templates": template_list,
            "sandboxes": sandbox_list,
            "remotes": remote_list,
            "remote_token": remote_token,
            "remote_count": len(remote_list),
            "show_filter": show or "all",
            "user": user,
            "owner_groups": owner_groups,
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "total_count": total_count,
            "sandbox_backend": os.environ.get("LUCENT_SANDBOX_BACKEND", "docker").lower(),
        },
    )


@router.post("/sandboxes/templates/create")
async def create_template_web(
    request: Request,
    name: str = Form(...),
    description: str = Form(default=""),
    image: str = Form(default="python:3.12-slim"),
    repo_url: str = Form(default=""),
    branch: str = Form(default="main"),
    setup_commands: str = Form(default=""),
    env_vars: str = Form(default=""),
    docker_bind_mounts: str = Form(default=""),
    extra_hosts: str = Form(default=""),
    working_dir: str = Form(default="/workspace"),
    memory_limit: str = Form(default="2g"),
    cpu_limit: float = Form(default=2.0),
    disk_limit: str = Form(default="10g"),
    network_mode: str = Form(default="none"),
    allowed_hosts: str = Form(default=""),
    timeout_seconds: int = Form(default=1800),
    owner_scope: str = Form(default="me"),
    csrf_token: str = Form(default=""),
):
    """Create a new sandbox template."""
    user = await get_user_context(request)
    _require_admin_or_owner(user)
    await _check_csrf(request, form_token=csrf_token)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    repo = SandboxTemplateRepository(pool)
    owner_user_id, owner_group_id = await _resolve_owner_scope(
        {"owner_scope": owner_scope},
        user,
        pool,
    )

    try:
        await repo.create(
            name=name.strip(),
            organization_id=str(user.organization_id),
            description=description.strip(),
            image=image,
            repo_url=repo_url.strip() or None,
            branch=(branch.strip() or None) if repo_url.strip() else None,
            setup_commands=[c.strip() for c in setup_commands.splitlines() if c.strip()],
            env_vars=_parse_env_vars(env_vars),
            docker_bind_mounts=_parse_docker_bind_mounts(docker_bind_mounts),
            extra_hosts=_parse_extra_hosts(extra_hosts),
            working_dir=working_dir.strip() or "/workspace",
            memory_limit=memory_limit,
            cpu_limit=cpu_limit,
            disk_limit=disk_limit,
            network_mode=network_mode,
            allowed_hosts=[host.strip() for host in allowed_hosts.splitlines() if host.strip()],
            timeout_seconds=timeout_seconds,
            created_by=str(user.id),
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
        )
    except ValueError as exc:
        return RedirectResponse(f"/sandboxes?error={quote(str(exc))}", status_code=303)
    return RedirectResponse("/sandboxes", status_code=303)


@router.get("/sandboxes/templates/{template_id}/edit", response_class=HTMLResponse)
async def edit_template_page(request: Request, template_id: str):
    """Edit a sandbox template."""
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    repo = SandboxTemplateRepository(pool)
    role_value = user.role if isinstance(user.role, str) else user.role.value
    tpl = await repo.get_accessible(
        template_id,
        str(user.organization_id),
        str(user.id),
        user_role=role_value,
    )
    if not tpl:
        raise HTTPException(404, "Template not found")
    user_map, group_map = await _resolve_owner_maps(str(user.id), str(user.organization_id), pool, [tpl])
    tpl = _attach_owner_names([tpl], user_map, group_map)[0]
    owner_groups = await _get_user_groups(pool, str(user.id), str(user.organization_id))

    return templates.TemplateResponse(
        request,
        "sandbox_template_edit.html",
        {
            "template": tpl,
            "user": user,
            "owner_groups": owner_groups,
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
            "sandbox_backend": os.environ.get("LUCENT_SANDBOX_BACKEND", "docker").lower(),
        },
    )


@router.post("/sandboxes/templates/{template_id}/edit")
async def update_template_web(
    request: Request,
    template_id: str,
    name: str = Form(...),
    description: str = Form(default=""),
    image: str = Form(default="python:3.12-slim"),
    repo_url: str = Form(default=""),
    branch: str = Form(default="main"),
    setup_commands: str = Form(default=""),
    env_vars: str = Form(default=""),
    docker_bind_mounts: str = Form(default=""),
    extra_hosts: str = Form(default=""),
    working_dir: str = Form(default="/workspace"),
    memory_limit: str = Form(default="2g"),
    cpu_limit: float = Form(default=2.0),
    disk_limit: str = Form(default="10g"),
    network_mode: str = Form(default="none"),
    allowed_hosts: str = Form(default=""),
    timeout_seconds: int = Form(default=1800),
    owner_scope: str = Form(default="me"),
    csrf_token: str = Form(default=""),
):
    """Update a sandbox template."""
    user = await get_user_context(request)
    _require_admin_or_owner(user)
    await _check_csrf(request, form_token=csrf_token)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    repo = SandboxTemplateRepository(pool)
    owner_user_id, owner_group_id = await _resolve_owner_scope(
        {"owner_scope": owner_scope},
        user,
        pool,
    )

    try:
        await repo.update(
            template_id,
            str(user.organization_id),
            name=name.strip(),
            description=description.strip(),
            image=image,
            repo_url=repo_url.strip() or None,
            branch=(branch.strip() or None) if repo_url.strip() else None,
            setup_commands=[c.strip() for c in setup_commands.splitlines() if c.strip()],
            env_vars=_parse_env_vars(env_vars),
            docker_bind_mounts=_parse_docker_bind_mounts(docker_bind_mounts),
            extra_hosts=_parse_extra_hosts(extra_hosts),
            working_dir=working_dir.strip() or "/workspace",
            memory_limit=memory_limit,
            cpu_limit=cpu_limit,
            disk_limit=disk_limit,
            network_mode=network_mode,
            allowed_hosts=[host.strip() for host in allowed_hosts.splitlines() if host.strip()],
            timeout_seconds=timeout_seconds,
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
        )
    except ValueError as exc:
        return RedirectResponse(
            f"/sandboxes/templates/{template_id}/edit?error={quote(str(exc))}",
            status_code=303,
        )
    return RedirectResponse("/sandboxes", status_code=303)


@router.post("/sandboxes/templates/{template_id}/delete")
async def delete_template_web(request: Request, template_id: str):
    """Delete a sandbox template."""
    user = await get_user_context(request)
    _require_admin_or_owner(user)
    await _check_csrf(request)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    repo = SandboxTemplateRepository(pool)
    await repo.delete(template_id, str(user.organization_id))
    return RedirectResponse("/sandboxes", status_code=303)


@router.post("/sandboxes/templates/{template_id}/approve")
async def approve_template_web(request: Request, template_id: str):
    """Approve a proposed sandbox template for task and instance use."""
    user = await get_user_context(request)
    _require_admin_or_owner(user)
    await _check_csrf(request)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    repo = SandboxTemplateRepository(pool)
    existing = await repo.get(template_id, str(user.organization_id))
    if not existing:
        raise HTTPException(404, "Template not found")
    if existing.get("status") != "proposed":
        raise HTTPException(409, "Only proposed sandbox templates can be approved")
    template = await repo.set_status(
        template_id,
        str(user.organization_id),
        "approved",
        reviewed_by=str(user.id),
    )
    if not template:
        raise HTTPException(404, "Template not found")
    return RedirectResponse(
        f"/sandboxes/templates/{template_id}/edit?success={quote('Template approved.')}",
        status_code=303,
    )


@router.post("/sandboxes/templates/{template_id}/reject")
async def reject_template_web(request: Request, template_id: str):
    """Reject a proposed sandbox template so it cannot be dispatched."""
    user = await get_user_context(request)
    _require_admin_or_owner(user)
    await _check_csrf(request)
    pool = await get_pool()
    from lucent.db.sandbox_template import SandboxTemplateRepository

    repo = SandboxTemplateRepository(pool)
    existing = await repo.get(template_id, str(user.organization_id))
    if not existing:
        raise HTTPException(404, "Template not found")
    if existing.get("status") != "proposed":
        raise HTTPException(409, "Only proposed sandbox templates can be rejected")
    template = await repo.set_status(
        template_id,
        str(user.organization_id),
        "rejected",
        reviewed_by=str(user.id),
    )
    if not template:
        raise HTTPException(404, "Template not found")
    return RedirectResponse(
        f"/sandboxes/templates/{template_id}/edit?success={quote('Template rejected.')}",
        status_code=303,
    )


@router.post("/sandboxes/remotes/create")
async def create_remote_web(
    request: Request,
    name: str = Form(...),
    description: str = Form(default=""),
    csrf_token: str = Form(default=""),
):
    """Register a remote instance and issue its agent token (owner-only).

    The plaintext token is surfaced once via a redirect query param so the
    operator can copy it; it is never retrievable again.
    """
    user = await get_user_context(request)
    _require_owner(user)
    await _check_csrf(request, form_token=csrf_token)
    pool = await get_pool()
    from lucent.db.remotes import RemoteRepository

    repo = RemoteRepository(pool)
    try:
        _remote, plain_key = await repo.create(
            org_id=str(user.organization_id),
            name=name.strip(),
            created_by=str(user.id),
            description=description.strip() or None,
        )
    except Exception as exc:
        logger.info("Remote creation failed: %s", exc)
        return RedirectResponse(
            f"/sandboxes?tab=remotes&error={quote(str(exc))}", status_code=303
        )
    return RedirectResponse(
        f"/sandboxes?tab=remotes&new_token={quote(plain_key)}", status_code=303
    )


@router.post("/sandboxes/remotes/{remote_id}/rotate")
async def rotate_remote_token_web(request: Request, remote_id: str):
    """Rotate a remote's agent token; the previous token stops working."""
    user = await get_user_context(request)
    _require_owner(user)
    await _check_csrf(request)
    pool = await get_pool()
    from lucent.db.remotes import RemoteRepository

    repo = RemoteRepository(pool)
    plain_key = await repo.rotate_token(remote_id, str(user.organization_id))
    if plain_key is None:
        raise HTTPException(404, "Remote not found or revoked")
    return RedirectResponse(
        f"/sandboxes?tab=remotes&new_token={quote(plain_key)}", status_code=303
    )


@router.post("/sandboxes/remotes/{remote_id}/status")
async def set_remote_status_web(
    request: Request,
    remote_id: str,
    status: str = Form(...),
    csrf_token: str = Form(default=""),
):
    """Enable/disable/revoke a remote. Revoking invalidates its token."""
    user = await get_user_context(request)
    _require_owner(user)
    await _check_csrf(request, form_token=csrf_token)
    pool = await get_pool()
    from lucent.db.remotes import RemoteRepository

    repo = RemoteRepository(pool)
    remote = await repo.update(remote_id, str(user.organization_id), status=status)
    if not remote:
        raise HTTPException(404, "Remote not found")
    return RedirectResponse("/sandboxes?tab=remotes", status_code=303)


@router.post("/sandboxes/remotes/{remote_id}/requeue")
async def requeue_remote_tasks_web(request: Request, remote_id: str):
    """Unpin pending tasks from a remote so local dispatch can pick them up."""
    user = await get_user_context(request)
    _require_owner(user)
    await _check_csrf(request)
    pool = await get_pool()
    from lucent.db.remotes import RemoteRepository
    from lucent.db.requests import RequestRepository

    remote = await RemoteRepository(pool).get(remote_id, str(user.organization_id))
    if not remote:
        raise HTTPException(404, "Remote not found")
    await RequestRepository(pool).clear_remote_targeting(
        remote_id, str(user.organization_id)
    )
    return RedirectResponse("/sandboxes?tab=remotes", status_code=303)


@router.post("/sandboxes/launch")
async def launch_sandbox_web(
    request: Request,
    template_id: str = Form(...),
    name: str = Form(default=""),
    csrf_token: str = Form(default=""),
):
    """Launch a sandbox instance from a template."""
    user = await get_user_context(request)
    _require_org_membership(user)
    await _check_csrf(request, form_token=csrf_token)
    pool = await get_pool()
    # The custom_sandboxes entitlement: launching directly from this UI
    # bypasses task dispatch, so the dispatch gate would never refuse it.
    # Covers built-in templates too — the entitlement governs whether the
    # organization gets sandboxes at all.
    from lucent.services.entitlements import (
        CAPABILITY_SANDBOXES,
        capability_gate_message,
    )

    gate_error = await capability_gate_message(
        str(user.organization_id), CAPABILITY_SANDBOXES
    )
    if gate_error:
        raise HTTPException(409, gate_error)
    from lucent.db.sandbox_template import (
        SandboxTemplateRepository,
        get_authorized_templates_pool,
    )
    from lucent.sandbox.manager import get_sandbox_manager
    from lucent.sandbox.models import SandboxConfig

    tpl_pool = await get_authorized_templates_pool(
        pool, {"id": str(user.id), "organization_id": str(user.organization_id)}
    )
    tpl_repo = SandboxTemplateRepository(tpl_pool)
    tpl = await tpl_repo.get_usable_template(template_id)
    if not tpl:
        raise HTTPException(404, "Template not found")
    if tpl.get("status") != "approved":
        raise HTTPException(409, "Sandbox template must be approved before launch")

    provider = SecretRegistry.get()
    resolved_env_vars = await resolve_env_vars(tpl.get("env_vars") or {}, provider)
    config = SandboxConfig(
        name=name.strip() or f"{tpl['name']}-instance",
        image=tpl["image"],
        repo_url=tpl.get("repo_url"),
        branch=tpl.get("branch"),
        setup_commands=tpl.get("setup_commands") or [],
        env_vars=resolved_env_vars,
        working_dir=tpl.get("working_dir", "/workspace"),
        docker_bind_mounts=tpl.get("docker_bind_mounts") or [],
        extra_hosts=tpl.get("extra_hosts") or {},
        memory_limit=tpl.get("memory_limit", "2g"),
        cpu_limit=float(tpl.get("cpu_limit", 2.0)),
        disk_limit=tpl.get("disk_limit", "10g"),
        network_mode=tpl.get("network_mode", "none"),
        allowed_hosts=tpl.get("allowed_hosts") or [],
        timeout_seconds=tpl.get("timeout_seconds", 1800),
        organization_id=str(user.organization_id),
        requesting_user_id=str(user.id),
        template_id=template_id,
    )
    manager = get_sandbox_manager()
    await manager.create(config)
    return RedirectResponse("/sandboxes?tab=instances", status_code=303)


async def _get_sandbox_for_user_web(manager, user, sandbox_id: str) -> dict:
    """Fetch a sandbox for stop/destroy: owner or admin/owner only.

    Previously any org member could stop/destroy any org sandbox; the
    "only yours" decision (2026-10-01) restricts control to the owner,
    with admins/owners keeping full management.
    """
    sandbox = await manager.get(sandbox_id, str(user.organization_id))
    if not sandbox or str(sandbox.get("organization_id", "")) != str(user.organization_id):
        raise HTTPException(404, "Sandbox not found")
    role_value = user.role if isinstance(user.role, str) else user.role.value
    created_by = sandbox.get("created_by")
    if not is_admin_role(role_value) and (
        not created_by or str(created_by) != str(user.id)
    ):
        raise HTTPException(404, "Sandbox not found")
    return sandbox


@router.post("/sandboxes/{sandbox_id}/stop")
async def stop_sandbox_web(request: Request, sandbox_id: str):
    """Stop a sandbox from the web UI.

    The manager decides whether the backend can preserve state; on a
    backend that cannot (ACI) this destroys the sandbox and records it as
    ``destroyed``.
    """
    user = await get_user_context(request)
    _require_org_membership(user)
    await _check_csrf(request)
    from lucent.sandbox.manager import get_sandbox_manager

    await _get_sandbox_for_user_web(get_sandbox_manager(), user, sandbox_id)
    await get_sandbox_manager().stop(sandbox_id)
    return RedirectResponse("/sandboxes?tab=instances", status_code=303)


@router.post("/sandboxes/{sandbox_id}/destroy")
async def destroy_sandbox_web(request: Request, sandbox_id: str):
    """Destroy a sandbox from the web UI."""
    user = await get_user_context(request)
    _require_org_membership(user)
    await _check_csrf(request)
    from lucent.sandbox.manager import get_sandbox_manager

    await _get_sandbox_for_user_web(get_sandbox_manager(), user, sandbox_id)
    await get_sandbox_manager().destroy(sandbox_id)
    return RedirectResponse("/sandboxes?tab=instances", status_code=303)


@router.post("/sandboxes/{sandbox_id}/exec")
async def exec_sandbox_web(request: Request, sandbox_id: str):
    """Execute a command in a sandbox from the web UI.

    Uses session cookie auth + CSRF validation so the frontend
    never needs to handle bearer tokens.
    """
    user = await get_user_context(request)
    _require_admin_or_owner(user)
    csrf_token = request.headers.get("X-CSRF-Token", "")
    await _check_csrf(request, form_token=csrf_token)

    from lucent.sandbox.manager import get_sandbox_manager

    manager = get_sandbox_manager()
    sandbox = await manager.get(sandbox_id, str(user.organization_id))
    if not sandbox or str(sandbox.get("organization_id", "")) != str(user.organization_id):
        raise HTTPException(404, "Sandbox not found")

    body = await request.json()
    command = body.get("command", "")
    timeout = min(body.get("timeout", 30), 300)

    if not command:
        return JSONResponse({"error": "No command provided"}, status_code=400)

    result = await manager.exec(sandbox_id, command, timeout=timeout)
    return JSONResponse({
        "exit_code": result.exit_code,
        "stdout": result.stdout,
        "stderr": result.stderr,
    })
