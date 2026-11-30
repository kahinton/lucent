"""HTTP routes for the guided provider onboarding wizard.

These routes are the thin transport around :mod:`lucent.services.setup_wizard`.
They own authentication, CSRF and the opaque wizard cookie; every ordering rule
and every write lives in the service, so the same state machine is exercisable
without an HTTP round trip.

The responses are JSON for API/fetch callers. A browser navigating to
``GET /setup/wizard`` (``Accept: text/html``) gets the step-by-step page rendered
from the same payload, so the page and the state machine cannot disagree.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from lucent.api.deps import CurrentUser
from lucent.auth_providers import CSRF_FIELD_NAME, get_cookie_params
from lucent.db import get_pool
from lucent.services.setup_wizard import (
    WIZARD_COOKIE_NAME,
    SetupWizardError,
    choose_model,
    choose_provider,
    finish_setup,
    run_discovery,
    submit_credentials,
    wizard_payload,
    wizard_store,
)

from ._shared import (
    _check_csrf,
    _get_csrf_for_request,
    _set_csrf_cookie,
    get_user_context,
    templates,
)

__all__ = ["router"]

router = APIRouter()

_ALLOWED_ROLES = {"owner", "admin", "hyperadmin"}


def _role_value(user: CurrentUser) -> str:
    role = user.role
    return str(getattr(role, "value", role)).lower()


def _require_admin(user: CurrentUser) -> None:
    """Configuring a workspace's provider is an owner/admin action."""
    if _role_value(user) not in _ALLOWED_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Only an owner or admin can configure providers.",
        )


async def _payload(request: Request) -> dict[str, Any]:
    """Read a form or JSON body as a plain mapping."""
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    form = await request.form()
    return {key: form.get(key) for key in form.keys()}


async def _check_request_csrf(request: Request, payload: dict[str, Any]) -> None:
    token = payload.get(CSRF_FIELD_NAME) or request.headers.get("x-csrf-token")
    await _check_csrf(request, form_token=str(token or ""))


async def _state_for(request: Request, user: CurrentUser):
    """The caller's wizard, created on first touch and bound to this user."""
    token = request.cookies.get(WIZARD_COOKIE_NAME)
    state = await wizard_store.get(token)
    if (
        state is None
        or state.user_id != str(user.id)
        or state.organization_id != str(user.organization_id)
    ):
        state = await wizard_store.create(
            user_id=str(user.id),
            organization_id=str(user.organization_id),
        )
        return state, True
    return state, False


def _respond(
    payload: dict[str, Any],
    *,
    state=None,
    fresh: bool = False,
    status_code: int = 200,
) -> JSONResponse:
    response = JSONResponse(payload, status_code=status_code)
    if fresh and state is not None:
        response.set_cookie(
            key=WIZARD_COOKIE_NAME,
            value=state.token,
            max_age=int(wizard_store.ttl_seconds),
            **get_cookie_params(),
        )
    return response


def _error(error: SetupWizardError) -> JSONResponse:
    return JSONResponse({"error": error.to_public_dict()}, status_code=error.status_code)


def _render_page(request: Request, payload: dict[str, Any], *, state, fresh: bool):
    """Render the wizard page from the same payload the JSON endpoint returns.

    The wizard cookie and the CSRF cookie are set here for the same reason
    :func:`_respond` sets the first one: a page load may be the request that
    creates the server-side state, and the following POSTs must find it.
    """
    csrf_token = _get_csrf_for_request(request)
    response = templates.TemplateResponse(
        request,
        "setup_wizard.html",
        {"state": payload, "csrf_token": csrf_token},
    )
    if fresh and state is not None:
        response.set_cookie(
            key=WIZARD_COOKIE_NAME,
            value=state.token,
            max_age=int(wizard_store.ttl_seconds),
            **get_cookie_params(),
        )
    _set_csrf_cookie(response, csrf_token)
    return response


# ── Step routes ────────────────────────────────────────────────────────────


@router.get("/setup/wizard")
async def wizard_state(request: Request):
    """Current step, the provider chooser, and any recorded discovery result."""
    user = await get_user_context(request)
    _require_admin(user)
    pool = await get_pool()
    state, fresh = await _state_for(request, user)

    if state.step == "done":
        payload = state.to_public_dict()
        payload["providers"] = []
    else:
        payload = await wizard_payload(pool, state)
    # A browser gets the page; fetch/API callers (and the routes' tests) get JSON.
    if "text/html" in (request.headers.get("accept") or "").lower():
        return _render_page(request, payload, state=state, fresh=fresh)
    return _respond(payload, state=state, fresh=fresh)


@router.post("/setup/wizard/provider")
async def wizard_choose_provider(request: Request):
    """Step 1 — choose the provider (and an endpoint when one is required)."""
    user = await get_user_context(request)
    _require_admin(user)
    payload = await _payload(request)
    await _check_request_csrf(request, payload)
    state, fresh = await _state_for(request, user)
    try:
        await choose_provider(
            wizard_store,
            state.token,
            str(payload.get("provider") or ""),
            base_url=(str(payload["base_url"]) if payload.get("base_url") else None),
        )
    except SetupWizardError as exc:
        return _error(exc)
    pool = await get_pool()
    return _respond(await wizard_payload(pool, state), state=state, fresh=fresh)


@router.post("/setup/wizard/credentials")
async def wizard_credentials(request: Request):
    """Step 2 — submit an API key for the chosen provider."""
    user = await get_user_context(request)
    _require_admin(user)
    payload = await _payload(request)
    await _check_request_csrf(request, payload)
    state, fresh = await _state_for(request, user)
    try:
        await submit_credentials(
            wizard_store,
            state.token,
            str(payload.get("api_key") or ""),
            base_url=(str(payload["base_url"]) if payload.get("base_url") else None),
        )
    except SetupWizardError as exc:
        return _error(exc)
    pool = await get_pool()
    return _respond(await wizard_payload(pool, state), state=state, fresh=fresh)


@router.post("/setup/wizard/discover")
async def wizard_discover(request: Request):
    """Step 3 — (re)run model discovery for the chosen provider."""
    user = await get_user_context(request)
    _require_admin(user)
    payload = await _payload(request)
    await _check_request_csrf(request, payload)
    state, fresh = await _state_for(request, user)
    try:
        await run_discovery(wizard_store, state.token)
    except SetupWizardError as exc:
        return _error(exc)
    pool = await get_pool()
    return _respond(await wizard_payload(pool, state), state=state, fresh=fresh)


@router.post("/setup/wizard/model")
async def wizard_model(request: Request):
    """Step 4 — pick the default model from those the provider offered."""
    user = await get_user_context(request)
    _require_admin(user)
    payload = await _payload(request)
    await _check_request_csrf(request, payload)
    state, fresh = await _state_for(request, user)
    manual_raw = payload.get("manual")
    manual = str(manual_raw).strip().lower() in {"1", "true", "yes", "on"} if manual_raw else False
    try:
        await choose_model(
            wizard_store,
            state.token,
            str(payload.get("model_id") or ""),
            manual=manual,
        )
    except SetupWizardError as exc:
        return _error(exc)
    pool = await get_pool()
    return _respond(await wizard_payload(pool, state), state=state, fresh=fresh)


@router.post("/setup/wizard/finish")
async def wizard_finish(request: Request):
    """Step 5 — persist the org-owned backend, model and default selection."""
    user = await get_user_context(request)
    _require_admin(user)
    payload = await _payload(request)
    await _check_request_csrf(request, payload)
    state, fresh = await _state_for(request, user)
    pool = await get_pool()
    try:
        result = await finish_setup(
            pool,
            wizard_store,
            state.token,
            organization_id=str(user.organization_id) if user.organization_id else None,
            user_id=str(user.id),
        )
    except SetupWizardError as exc:
        return _error(exc)
    return _respond({"step": "done", "completed": True, "result": result}, state=state, fresh=fresh)


@router.post("/setup/wizard/cancel")
async def wizard_cancel(request: Request):
    """Abandon the wizard. Nothing has been written, so this only drops state."""
    user = await get_user_context(request)
    payload = await _payload(request)
    await _check_request_csrf(request, payload)
    token = request.cookies.get(WIZARD_COOKIE_NAME)
    state = await wizard_store.get(token)
    # Only the owner of a wizard may drop it; a stray cookie cannot cancel
    # someone else's flow.
    if state is not None and state.user_id == str(user.id):
        await wizard_store.delete(token)
    response = JSONResponse({"step": "provider", "cancelled": True})
    response.delete_cookie(WIZARD_COOKIE_NAME, path="/")
    return response
