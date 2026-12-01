"""Web routes for Lucent handoffs and user-interaction messages."""

from math import ceil
from urllib.parse import urlparse

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from lucent.auth_providers import CSRF_COOKIE_NAME
from lucent.db import get_pool
from lucent.db.user_interactions import (
    MAX_BULK_CLOSE_INTERACTIONS,
    UserInteractionRepository,
)

from ._shared import (
    _check_csrf,
    _get_csrf_for_request,
    _set_csrf_cookie,
    get_user_context,
    templates,
)

router = APIRouter()

ALLOWED_PER_PAGE = {10, 25, 50}


class _BulkCloseBody(BaseModel):
    interaction_ids: list[str] = Field(default_factory=list)
    status: str = Field(..., description="Target close status: resolved or dismissed")


def _reference_url(ref: dict) -> str:
    if ref.get("url"):
        return str(ref["url"])
    ref_type = ref.get("reference_type")
    ref_id = ref.get("reference_id")
    if ref_type == "request" and ref_id:
        return f"/activity/{ref_id}"
    if ref_type == "task" and ref_id:
        metadata = ref.get("metadata") if isinstance(ref.get("metadata"), dict) else {}
        request_id = metadata.get("request_id")
        if request_id:
            return f"/activity/{request_id}#task-{ref_id}"
    if ref_type == "memory" and ref_id:
        return f"/memories/{ref_id}"
    if ref_type == "user_file" and ref_id:
        return f"/files/{ref_id}"
    if ref_type == "workflow" and ref_id:
        return f"/workflows/{ref_id}"
    if ref_type == "llm_session" and ref_id:
        return f"/chat/{ref_id}"
    return ""


def _is_handoff_reference(ref: dict) -> bool:
    url = str(ref.get("url") or "").strip()
    if not url:
        return False
    parsed = urlparse(url)
    path = parsed.path or url
    normalized_path = path.rstrip("/") or "/"
    return normalized_path == "/handoffs" or normalized_path.startswith("/handoffs/")


def _display_references(interaction: dict) -> list[dict]:
    """Return references useful to humans on the handoff detail page.

    Raw references still stay attached to the interaction for daemon/chat
    grounding. This filters out operational run IDs and self-links that are
    useful to Lucent but distracting or misleading to people.
    """
    visible: list[dict] = []
    seen_destinations: set[str] = set()
    for ref in interaction.get("references") or []:
        ref_type = ref.get("reference_type")
        if ref_type == "schedule_run":
            continue
        if _is_handoff_reference(ref):
            continue
        destination = _reference_url(ref).strip()
        dedupe_key = destination or f"{ref_type}:{ref.get('reference_id') or ref.get('label')}"
        if dedupe_key in seen_destinations:
            continue
        seen_destinations.add(dedupe_key)
        visible.append(ref)

    order = {
        "workflow": 0,
        "request": 1,
        "task": 2,
        "task_output": 3,
        "user_file": 4,
        "memory": 5,
        "llm_session": 6,
        "url": 7,
        "other": 8,
    }
    return sorted(visible, key=lambda r: order.get(r.get("reference_type"), 99))


async def _get_or_create_interaction_chat_session(pool, user, interaction: dict) -> dict:
    """Return the persistent embedded chat session for this handoff.

    Handoffs are not just static messages; opening one starts a focused Lucent
    session from the handoff thread and attached references.
    """
    from lucent.api.routers.chat import _resolve_chat_model
    from lucent.db.llm_sessions import LLMSessionRepository

    interaction_id = str(interaction["id"])
    org_id = str(user.organization_id)
    user_id = str(user.id)
    model = _resolve_chat_model()
    engine_name = None
    try:
        from lucent.llm import get_engine_for_model

        engine_name = get_engine_for_model(model).name
    except Exception:
        engine_name = None

    agent_definition_id = None
    agent_name = "Lucent"
    try:
        from lucent.db.definitions import DefinitionRepository

        agents = (
            await DefinitionRepository(pool).list_agents(
                org_id,
                status="active",
                limit=500,
                requester_user_id=user_id,
                requester_role=str(user.role),
            )
        )["items"]
        for agent in agents:
            if str(agent.get("name") or "").strip().lower() == "lucent":
                agent_definition_id = str(agent["id"])
                agent_name = str(agent.get("name") or "Lucent")
                break
    except Exception:
        agent_definition_id = None

    base_metadata = {
        "interaction_id": interaction_id,
        "surface": "handoff",
        "session_surface": "handoff",
        "initiator": "lucent",
        "initiator_source": interaction.get("source"),
        "initiator_user_id": str(interaction.get("created_by") or "") or None,
        "participant_user_id": user_id,
        "interaction_type": interaction.get("interaction_type"),
        "source": interaction.get("source"),
        "agent_name": agent_name,
    }
    existing = await LLMSessionRepository(pool).find_embedded_interaction_session(
        org_id=org_id,
        user_id=user_id,
        interaction_id=interaction_id,
    )
    if existing:
        session = dict(existing)
        metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
        updates = {
            "metadata": {**metadata, **base_metadata},
        }
        if not session.get("model"):
            updates["model"] = model
        if engine_name and not session.get("engine"):
            updates["engine"] = engine_name
        if agent_definition_id and not session.get("agent_definition_id"):
            updates["agent_definition_id"] = agent_definition_id
        if updates["metadata"] != metadata or len(updates) > 1:
            updated = await LLMSessionRepository(pool).update_session(
                str(session["id"]),
                org_id,
                user_id=user_id,
                **updates,
            )
            if updated:
                return updated
        return session

    repo = LLMSessionRepository(pool)
    session = await repo.create_session(
        org_id=org_id,
        user_id=user_id,
        kind="embedded_chat",
        title=f"Handoff: {interaction.get('title') or 'Lucent message'}"[:256],
        engine=engine_name,
        model=model,
        agent_definition_id=agent_definition_id,
        metadata=base_metadata,
    )
    for message in interaction.get("messages") or []:
        role = "user" if message.get("sender_type") == "user" else "assistant"
        await repo.add_message(
            session["id"],
            role=role,
            content=message.get("body") or "",
            org_id=org_id,
            user_id=user_id,
            metadata={
                "source": "user_interaction_seed",
                "interaction_id": interaction_id,
                "interaction_message_id": str(message.get("id")),
                "sender_type": message.get("sender_type"),
            },
        )
    return session


def _status_filter(status: str | None) -> tuple[str | None, bool]:
    if status in {"open", "waiting_on_user", "responded", "resolved", "dismissed"}:
        return status, status in {"resolved", "dismissed"}
    if status == "all":
        return None, True
    return None, False


@router.get("/handoffs", response_class=HTMLResponse)
async def handoffs_list(
    request: Request,
    status: str | None = None,
    q: str | None = None,
    page: int = 1,
    per_page: int = 25,
):
    """Lucent handoffs — questions, decisions, and updates from Lucent."""
    user = await get_user_context(request)
    pool = await get_pool()
    repo = UserInteractionRepository(pool)

    page = max(1, page)
    per_page = per_page if per_page in ALLOWED_PER_PAGE else 25
    offset = (page - 1) * per_page
    search_query = (q or "").strip() or None
    status_value, include_resolved = _status_filter(status)
    result = await repo.list_interactions(
        org_id=str(user.organization_id),
        user_id=str(user.id),
        status=status_value,
        include_resolved=include_resolved,
        limit=per_page,
        offset=offset,
        search=search_query,
    )
    items = result["items"]
    total_count = result["total_count"]
    total_pages = ceil(total_count / per_page) if total_count else 1

    needs_response = [item for item in items if item.get("needs_response")]
    unread = [
        item for item in items
        if not item.get("needs_response") and item.get("is_unread")
    ]
    other = [
        item for item in items
        if not item.get("needs_response") and not item.get("is_unread")
    ]
    attention_count = await repo.count_attention_needed(
        org_id=str(user.organization_id),
        user_id=str(user.id),
    )

    return templates.TemplateResponse(
        request,
        "user_interactions_list.html",
        {
            "user": user,
            "items": items,
            "needs_response": needs_response,
            "unread": unread,
            "other": other,
            "attention_count": attention_count,
            "filter_status": status or "active",
            "search_query": search_query,
            "page": min(page, total_pages),
            "per_page": per_page,
            "total_pages": total_pages,
            "total_count": total_count,
            # Read the double-submit token the page will send back as
            # X-CSRF-Token, mirroring the other session-cookie list routes.
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
        },
    )


@router.get("/handoffs/{interaction_id}", response_class=HTMLResponse)
async def handoff_detail(request: Request, interaction_id: str):
    """Show an interaction thread with attached context and reply controls."""
    user = await get_user_context(request)
    pool = await get_pool()
    repo = UserInteractionRepository(pool)
    interaction = await repo.get_interaction(
        interaction_id,
        str(user.organization_id),
        user_id=str(user.id),
    )
    if not interaction:
        raise HTTPException(404, "Handoff not found")
    await repo.mark_viewed(
        interaction_id=interaction_id,
        org_id=str(user.organization_id),
        user_id=str(user.id),
    )
    request.state.user_interaction_count = await repo.count_attention_needed(
        org_id=str(user.organization_id),
        user_id=str(user.id),
    )
    chat_session = await _get_or_create_interaction_chat_session(pool, user, interaction)

    csrf_token = _get_csrf_for_request(request)
    response = templates.TemplateResponse(
        request,
        "user_interaction_detail.html",
        {
            "user": user,
            "interaction": interaction,
            "display_references": _display_references(interaction),
            "interaction_chat_session": chat_session,
            "csrf_token": csrf_token,
        },
    )
    _set_csrf_cookie(response, csrf_token)
    return response


@router.post("/handoffs/{interaction_id}/reply", response_class=HTMLResponse)
async def handoff_reply(
    request: Request,
    interaction_id: str,
    body: str = Form(...),
    chat_session_id: str = Form(""),
    inline_chat: str = Form(""),
):
    """Reply to a Lucent interaction; the daemon can read the response later."""
    await _check_csrf(request)
    user = await get_user_context(request)
    content = body.strip()
    if not content:
        raise HTTPException(400, "Reply cannot be empty")
    if len(content) > 20000:
        raise HTTPException(422, "Reply must be at most 20,000 characters")

    pool = await get_pool()
    repo = UserInteractionRepository(pool)
    existing = await repo.get_interaction(
        interaction_id,
        str(user.organization_id),
        user_id=str(user.id),
    )
    if not existing:
        raise HTTPException(404, "Handoff not found")
    try:
        await repo.add_message(
            interaction_id=interaction_id,
            org_id=str(user.organization_id),
            sender_type="user",
            sender_user_id=str(user.id),
            body=content,
            metadata={
                "source": "inline-chat" if inline_chat else "web-ui",
                "llm_session_id": chat_session_id or None,
            },
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(f"/handoffs/{interaction_id}", status_code=303)


@router.post("/handoffs/{interaction_id}/resolve", response_class=HTMLResponse)
async def handoff_resolve(
    request: Request,
    interaction_id: str,
    note: str = Form(""),
):
    """Mark a handoff resolved."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    repo = UserInteractionRepository(pool)
    result = await repo.resolve_interaction(
        interaction_id=interaction_id,
        org_id=str(user.organization_id),
        user_id=str(user.id),
        note=note.strip() or None,
    )
    if not result:
        raise HTTPException(404, "Handoff not found")
    return RedirectResponse(f"/handoffs/{interaction_id}", status_code=303)


@router.post("/handoffs/{interaction_id}/dismiss", response_class=HTMLResponse)
async def handoff_dismiss(
    request: Request,
    interaction_id: str,
    note: str = Form(""),
):
    """Dismiss a handoff without asking the daemon to continue."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    repo = UserInteractionRepository(pool)
    result = await repo.dismiss_interaction(
        interaction_id=interaction_id,
        org_id=str(user.organization_id),
        user_id=str(user.id),
        note=note.strip() or None,
    )
    if not result:
        raise HTTPException(404, "Handoff not found")
    return RedirectResponse("/handoffs", status_code=303)


@router.post("/handoffs/bulk-close")
async def handoffs_bulk_close(request: Request, body: _BulkCloseBody):
    """Close many handoffs for the current user, with per-item outcomes.

    This is a session-cookie route (not the bearer-key API) and CSRF travels in
    the ``X-CSRF-Token`` header, matching the other session-cookie JSON routes:
    the caller is the handoffs page itself, not a machine client. Every item is
    scoped to the effective user, so a cross-user id is reported ``not_found``
    exactly like an id that does not exist.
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
    if not body.interaction_ids:
        return JSONResponse(
            {"detail": "At least one interaction id is required"}, status_code=400
        )
    if len(body.interaction_ids) > MAX_BULK_CLOSE_INTERACTIONS:
        return JSONResponse(
            {
                "detail": (
                    f"At most {MAX_BULK_CLOSE_INTERACTIONS} interactions can be "
                    "closed at once"
                )
            },
            status_code=400,
        )

    pool = await get_pool()
    repo = UserInteractionRepository(pool)
    try:
        return await repo.close_interactions_bulk(
            interaction_ids=body.interaction_ids,
            org_id=str(user.organization_id),
            user_id=str(user.id),
            status=body.status,
        )
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
