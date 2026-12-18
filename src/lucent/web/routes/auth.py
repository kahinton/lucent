"""Authentication routes — login, logout, setup."""

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    SESSION_COOKIE_NAME,
    SESSION_TTL_HOURS,
    create_initial_user,
    create_session,
    destroy_session,
    generate_csrf_token,
    get_auth_provider,
    get_cookie_params,
    is_first_run,
    validate_password_complexity,
)
from lucent.bootstrap import (
    enable_initial_setup_models as _enable_initial_setup_models,
)
from lucent.bootstrap import (
    list_initial_setup_models as _list_initial_setup_models,
)
from lucent.db import SsoConnectionRepository, get_pool

# Re-exported so callers/tests can patch ``ModelRepository.<method>`` through
# this module; the model-listing/enabling logic itself now lives in
# ``lucent.bootstrap`` (shared with the non-interactive CLI).
from lucent.db.models import ModelRepository  # noqa: F401
from lucent.identity import safe_return_to
from lucent.public_url import mcp_endpoint_url

from ._shared import (
    _check_csrf,
    _get_csrf_for_request,
    _set_csrf_cookie,
    templates,
)

__all__ = [
    "router",
    "ModelRepository",
    "_list_initial_setup_models",
    "_enable_initial_setup_models",
]

logger = logging.getLogger(__name__)

router = APIRouter()


async def _render_login_page(
    request: Request,
    *,
    error: str | None = None,
    status_code: int = 200,
    next_url: str = "/",
):
    """Render login with a synchronized CSRF form token and cookie."""
    csrf_token = _get_csrf_for_request(request)
    provider = await get_auth_provider()

    sso_connections: list[dict] = []
    single_organization = True
    signup_enabled = False
    try:
        pool = await get_pool()
        connection_repo = SsoConnectionRepository(pool)
        sso_connections = await connection_repo.list_public()
        single_organization = len(
            {str(row["organization_id"]) for row in sso_connections}
        ) <= 1
        from lucent.web.routes.identity_routes import signup_enabled as _signup_enabled

        signup_enabled = _signup_enabled()
    except Exception:  # noqa: BLE001 — the login page must render even if this fails
        logger.warning("Could not load SSO connections for the login page", exc_info=True)

    # `notice` is a fixed code from a known set, never free text, so the page
    # cannot be used to render attacker-authored sentences in a trusted context.
    from lucent.web.routes.identity_routes import LOGIN_MESSAGES

    notice_code = request.query_params.get("notice")
    notice = LOGIN_MESSAGES.get(notice_code or "")

    response = templates.TemplateResponse(
        request,
        "login.html",
        {
            "error": error,
            "notice": notice,
            "csrf_token": csrf_token,
            "csrf_field_name": CSRF_FIELD_NAME,
            "next_url": next_url,
            "fields": provider.get_login_fields(),
            "sso_connections": sso_connections,
            "single_organization": single_organization,
            "signup_enabled": signup_enabled,
        },
        status_code=status_code,
    )
    _set_csrf_cookie(response, csrf_token)
    return response


async def _render_setup_page(
    request: Request,
    pool,
    *,
    error: str | None = None,
    status_code: int = 200,
    display_name: str = "",
    email: str = "",
    selected_model_ids: set[str] | None = None,
):
    """Render setup with the currently available model choices."""
    models = await _list_initial_setup_models(pool)
    selected_ids = selected_model_ids
    if selected_ids is None:
        selected_ids = {model["id"] for model in models if model.get("is_enabled")}
    csrf_token = _get_csrf_for_request(request)
    response = templates.TemplateResponse(
        request,
        "setup.html",
        {
            "error": error,
            "csrf_token": csrf_token,
            "csrf_field_name": CSRF_FIELD_NAME,
            "models": models,
            "selected_model_ids": selected_ids,
            "display_name": display_name,
            "email": email,
        },
        status_code=status_code,
    )
    _set_csrf_cookie(response, csrf_token)
    return response


# =============================================================================
# Authentication Routes (unauthenticated)
# =============================================================================


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str | None = None, next: str | None = None):
    """Render the login page."""
    pool = await get_pool()
    first_run = await is_first_run(pool)
    if first_run:
        return RedirectResponse(url="/setup", status_code=303)

    # Where to send the user after a successful login. Same-origin relative
    # paths only; anything else (absolute URLs, ``//host``) falls back to "/".
    next_url = safe_return_to(next)

    # If already logged in, redirect to the requested page (not always chat).
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if session_token:
        from lucent.auth_providers import validate_session

        user = await validate_session(pool, session_token)
        if user:
            return RedirectResponse(next_url, status_code=303)

    return await _render_login_page(request, error=error, next_url=next_url)


@router.post("/login")
async def login_submit(request: Request):
    """Handle login form submission."""
    form = await request.form()
    csrf_form_token = str(form.get(CSRF_FIELD_NAME, ""))
    await _check_csrf(request, form_token=csrf_form_token)

    # Carried through the form from the GET page; validated again here because
    # a hidden field is attacker-controlled. A rejected value falls back to "/".
    next_url = safe_return_to(str(form.get("next") or ""))

    # Rate limit login attempts by IP (proxy-aware)
    from lucent.rate_limit import get_client_ip, get_login_limiter

    client_ip = get_client_ip(request)
    limiter = get_login_limiter()
    allowed, retry_after = limiter.check(client_ip)
    if not allowed:
        logger.warning("Login rate limit exceeded for IP %s", client_ip)
        return await _render_login_page(
            request,
            error=f"Too many login attempts. Please try again in {retry_after} seconds.",
            status_code=429,
            next_url=next_url,
        )

    pool = await get_pool()
    credentials = {key: str(value) for key, value in form.items()}

    provider = await get_auth_provider()

    try:
        user = await provider.authenticate(credentials)
    except Exception:
        logger.exception("Error during authentication")
        return await _render_login_page(
            request,
            error="An unexpected error occurred. Please try again later.",
            status_code=500,
            next_url=next_url,
        )

    if user is None:
        logger.warning(
            "Failed login attempt from IP %s for user '%s'",
            client_ip,
            credentials.get("username", credentials.get("email", "unknown")),
        )
        return await _render_login_page(
            request,
            error="Invalid credentials. Please try again.",
            status_code=401,
            next_url=next_url,
        )

    # Create session
    try:
        token = await create_session(pool, user["id"])
    except Exception:
        logger.exception("Error creating session")
        return await _render_login_page(
            request,
            error="An unexpected error occurred. Please try again later.",
            status_code=500,
            next_url=next_url,
        )

    params = get_cookie_params()
    response = RedirectResponse(next_url, status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_HOURS * 3600,
        **params,
    )
    csrf = generate_csrf_token()
    _set_csrf_cookie(response, csrf)
    return response


@router.post("/logout")
async def logout(request: Request):
    """Log the current device out. Other devices stay signed in."""
    await _check_csrf(request)
    pool = await get_pool()

    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if session_token:
        await destroy_session(pool, session_token)

    response = RedirectResponse("/login", status_code=303)
    params = get_cookie_params()
    response.delete_cookie(key=SESSION_COOKIE_NAME, **params)
    response.delete_cookie(key="lucent_impersonate", **params)
    response.delete_cookie(key=CSRF_COOKIE_NAME, **params)
    return response


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request, error: str | None = None):
    """Render the initial setup page."""
    pool = await get_pool()
    first_run = await is_first_run(pool)
    if not first_run:
        return RedirectResponse(url="/login", status_code=303)

    return await _render_setup_page(request, pool, error=error)


@router.post("/setup")
async def setup_submit(request: Request):
    """Handle first-run setup form submission."""
    await _check_csrf(request)
    pool = await get_pool()

    if not await is_first_run(pool):
        return RedirectResponse("/login", status_code=303)

    form = await request.form()
    display_name = str(form.get("display_name", "")).strip()
    email = str(form.get("email", "")).strip() or None
    password = str(form.get("password", ""))
    password_confirm = str(form.get("password_confirm", ""))
    selected_model_ids = [str(value) for value in form.getlist("enabled_models")]
    selected_model_set = set(selected_model_ids)

    if not display_name:
        return await _render_setup_page(
            request,
            pool,
            error="Display name is required.",
            status_code=400,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    if len(password) < 8:
        return await _render_setup_page(
            request,
            pool,
            error="Password must be at least 8 characters.",
            status_code=400,
            display_name=display_name,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    complexity_error = validate_password_complexity(password)
    if complexity_error:
        return await _render_setup_page(
            request,
            pool,
            error=complexity_error,
            status_code=400,
            display_name=display_name,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    if password != password_confirm:
        return await _render_setup_page(
            request,
            pool,
            error="Passwords do not match.",
            status_code=400,
            display_name=display_name,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    model_error = await _enable_initial_setup_models(pool, selected_model_ids)
    if model_error:
        return await _render_setup_page(
            request,
            pool,
            error=model_error,
            status_code=400,
            display_name=display_name,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    try:
        user, api_key = await create_initial_user(pool, display_name, email, password)
    except Exception:
        logger.exception("Error during initial user setup")
        return await _render_setup_page(
            request,
            pool,
            error="Setup failed due to an unexpected error. Please try again.",
            status_code=500,
            display_name=display_name,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    try:
        token = await create_session(pool, user["id"])
    except Exception:
        logger.exception("Error creating session after setup")
        return await _render_setup_page(
            request,
            pool,
            error="Account created but session failed. Please log in manually.",
            status_code=500,
            display_name=display_name,
            email=email or "",
            selected_model_ids=selected_model_set,
        )

    response = templates.TemplateResponse(
        request,
        "setup_complete.html",
        {
            "display_name": display_name,
            "api_key": api_key,
            # The MCP endpoint the person should paste into their client: the
            # deployment's public origin, not the container's host header.
            "mcp_url": mcp_endpoint_url(request),
        },
    )
    params = get_cookie_params()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_HOURS * 3600,
        **params,
    )
    _set_csrf_cookie(response, generate_csrf_token())
    return response
