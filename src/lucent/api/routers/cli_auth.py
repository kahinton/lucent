"""First-party CLI authorization endpoints.

Two browser-assisted flows let a local command-line client obtain a narrow,
long-lived API key without the user ever pasting one:

* **RFC 8628 device authorization** (``POST /device`` start, ``GET /device``
  human confirmation page, ``POST /token`` client poll).
* **RFC 7636 PKCE loopback redirect** (``GET /pkce/authorize``,
  ``POST /pkce/exchange``).

Both mint an ``api_keys`` row with ``scopes=["cli"]``. That scope is only a
genuine restriction because ``api/deps.py`` defines ``CLI_ALLOWED_ROUTES`` and
refuses every other REST endpoint for a CLI key; this module relies on that
allowlist and does not widen access by minting extra scopes.

Nothing here stores or logs a plaintext credential. Only SHA-256 hashes of
short-lived, single-use codes live in the database. The minted key's plaintext
is returned exactly once, in the response body.
"""

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from lucent.api.deps import AuthenticatedUser
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    SESSION_COOKIE_NAME,
    generate_csrf_token,
    get_cookie_params,
    validate_csrf_token,
    validate_session,
)
from lucent.db import ApiKeyRepository, get_pool
from lucent.public_url import public_base_url
from lucent.rate_limit import get_client_ip, get_rate_limiter

router = APIRouter(tags=["CLI Auth"])

DEVICE_CODE_TTL_MINUTES = 10
PKCE_CODE_TTL_MINUTES = 10
DEVICE_POLL_INTERVAL_SECONDS = 5
CLI_KEY_TTL_DAYS = 90

# Ambiguous glyphs (0/O, 1/I, …) are omitted: a human reads this code off a
# terminal and types it into a browser.
_USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXYZ23456789"
_USER_CODE_LENGTH = 8

_TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "web" / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


# ── Request bodies ────────────────────────────────────────────────────────


class DeviceStartRequest(BaseModel):
    application_name: str = Field(min_length=1, max_length=200)
    device_name: str = Field(min_length=1, max_length=200)


class DeviceTokenRequest(BaseModel):
    device_code: str = Field(min_length=1, max_length=512)
    grant_type: str | None = None


class PkceExchangeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=512)
    code_verifier: str = Field(min_length=1, max_length=256)
    redirect_uri: str | None = None


# ── Small helpers ─────────────────────────────────────────────────────────


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _new_user_code() -> str:
    raw = "".join(secrets.choice(_USER_CODE_ALPHABET) for _ in range(_USER_CODE_LENGTH))
    return f"{raw[:4]}-{raw[4:]}"


def _normalize_user_code(value: str) -> str:
    return "".join(ch for ch in value.upper() if ch.isalnum())


def _s256(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _token_error(error: str, description: str | None = None) -> JSONResponse:
    body: dict[str, str] = {"error": error}
    if description:
        body["error_description"] = description
    return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=body)


def _append_query(uri: str, params: dict[str, str | None]) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    for key, value in params.items():
        if value is not None:
            query.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _require_loopback_redirect(redirect_uri: str) -> None:
    """Reject any redirect target that is not a local loopback address.

    This is the boundary that keeps an attacker from turning the authorize
    endpoint into an open redirect that delivers an authorization code to a
    host they control. A rejection is an HTTP error, never a redirect.
    """
    if not redirect_uri:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect_uri is required",
        )
    parsed = urlsplit(redirect_uri)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect_uri must use http or https",
        )
    if parsed.username or parsed.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect_uri must not contain userinfo",
        )
    if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect_uri must target the loopback interface (127.0.0.1 or localhost)",
        )
    if parsed.fragment:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect_uri must not contain a fragment",
        )


# ── CSRF (double-submit cookie, same pattern as the web routes) ────────────


def _csrf_for_request(request: Request) -> str:
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    if existing and validate_csrf_token(existing):
        return existing
    return generate_csrf_token()


def _set_csrf_cookie(response, token: str) -> None:
    params = get_cookie_params()
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=token,
        httponly=False,
        samesite=params["samesite"],
        secure=params["secure"],
        path=params["path"],
        max_age=3600,
    )


def _require_csrf(request: Request, form_token: str) -> None:
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    if not cookie_token or not form_token or not hmac.compare_digest(cookie_token, form_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF validation failed",
        )


# ── Session-only auth for the browser half of the flow ────────────────────


async def _session_user_or_login(
    request: Request, pool, *, next_url: str | None = None
) -> dict:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    user = await validate_session(pool, token) if token else None
    if user is None:
        # Preserve the approval page the user was trying to reach. Without
        # `next`, login would land them on chat and silently bypass the
        # explicit Approve/Deny step.
        if next_url is None:
            next_url = request.url.path
            if request.url.query:
                next_url = f"{next_url}?{request.url.query}"
        raise HTTPException(
            status_code=303,
            headers={"Location": f"/login?next={quote(next_url, safe='')}"},
        )
    return user


def _render(request: Request, context: dict) -> HTMLResponse:
    return templates.TemplateResponse(request, "cli_authorize.html", context)


# ── Key minting ────────────────────────────────────────────────────────────


async def _mint_cli_key(
    pool,
    user_id: UUID,
    organization_id: UUID | None,
    device_name: str,
) -> tuple[str, dict]:
    """Mint a ``cli``-scoped key and return ``(plaintext, record)``.

    The plaintext is returned here and must only be placed in the HTTP
    response; it is never logged. If the exact ``cli:<device>`` name already
    exists for this user (a second login from the same host within the key's
    90-day life), a short suffix keeps creation from failing while preserving
    the prefix contract.
    """
    repo = ApiKeyRepository(pool)
    expires_at = datetime.now(timezone.utc) + timedelta(days=CLI_KEY_TTL_DAYS)
    base_name = f"cli:{device_name}"[:180]
    try:
        record, plaintext = await repo.create(
            user_id=user_id,
            organization_id=organization_id,
            name=base_name,
            scopes=["cli"],
            expires_at=expires_at,
        )
    except ValueError:
        record, plaintext = await repo.create(
            user_id=user_id,
            organization_id=organization_id,
            name=f"{base_name}-{secrets.token_hex(3)}"[:200],
            scopes=["cli"],
            expires_at=expires_at,
        )
    return plaintext, record


def _key_response(plaintext: str, record: dict) -> JSONResponse:
    return JSONResponse(
        {
            "access_token": plaintext,
            "token_type": "Bearer",
            "expires_in": CLI_KEY_TTL_DAYS * 86400,
            "scopes": record.get("scopes") or ["cli"],
            "key_name": record.get("name"),
            "organization_id": (
                str(record["organization_id"]) if record.get("organization_id") else None
            ),
        }
    )


# ── B1: start the device flow ──────────────────────────────────────────────


@router.post("/device")
async def start_device_authorization(
    request: Request,
    body: DeviceStartRequest,
    pool=Depends(get_pool),
):
    """Create a pending device authorization request (RFC 8628 §3.1)."""
    rate = get_rate_limiter().check_rate_limit(f"cli-device:{get_client_ip(request)}")
    if not rate.allowed:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": "rate_limited"},
            headers=rate.headers,
        )

    device_code = secrets.token_urlsafe(32)
    user_code = _new_user_code()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=DEVICE_CODE_TTL_MINUTES)

    await pool.execute(
        """
        INSERT INTO cli_device_codes
            (device_code_hash, user_code_hash, application_name, device_name,
             expires_at, poll_interval_seconds, last_polled_at)
        VALUES ($1, $2, $3, $4, $5, $6, NOW())
        """,
        _sha256_hex(device_code),
        _sha256_hex(_normalize_user_code(user_code)),
        body.application_name.strip(),
        body.device_name.strip(),
        expires_at,
        DEVICE_POLL_INTERVAL_SECONDS,
    )

    verification_uri = public_base_url(request).rstrip("/") + "/api/auth/cli/device"
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": verification_uri,
        "expires_in": DEVICE_CODE_TTL_MINUTES * 60,
        "interval": DEVICE_POLL_INTERVAL_SECONDS,
    }


# ── B2: the human confirmation page ────────────────────────────────────────


async def _device_row_by_user_code(pool, user_code: str) -> dict | None:
    row = await pool.fetchrow(
        """
        SELECT id, status, application_name, device_name, expires_at
        FROM cli_device_codes
        WHERE user_code_hash = $1
        """,
        _sha256_hex(_normalize_user_code(user_code)),
    )
    return dict(row) if row else None


async def _organization_name(pool, organization_id) -> str:
    if organization_id is None:
        return "Personal workspace"
    name = await pool.fetchval(
        "SELECT name FROM organizations WHERE id = $1", organization_id
    )
    return name or "Unknown workspace"


@router.get("/device", response_class=HTMLResponse)
async def device_confirmation_page(
    request: Request,
    user_code: str | None = None,
    pool=Depends(get_pool),
):
    """Render the approval page — the defence against device-code phishing.

    The page names the requesting application, the device, and the workspace
    the key would belong to, and nothing happens until the signed-in human
    presses Approve. A raw code can never complete the flow on its own.
    """
    session_user = await _session_user_or_login(request, pool)
    csrf_token = _csrf_for_request(request)

    def render(context: dict) -> HTMLResponse:
        ctx = {
            "csrf_token": csrf_token,
            "csrf_field_name": CSRF_FIELD_NAME,
            "organization_name": None,
            "device": None,
            "user_code": (user_code or "").strip(),
            "mode": "enter",
            "message": None,
        }
        ctx.update(context)
        response = _render(request, ctx)
        _set_csrf_cookie(response, csrf_token)
        return response

    user_code = (user_code or "").strip()
    if not user_code:
        return render({"mode": "enter"})

    row = await _device_row_by_user_code(pool, user_code)
    if row is None:
        return render(
            {
                "mode": "error",
                "message": (
                    "That code is not recognized. Check the code in your terminal "
                    "and try again."
                ),
            }
        )

    if row["expires_at"] <= datetime.now(timezone.utc):
        return render(
            {
                "mode": "error",
                "message": "That code has expired. Start the login again from your terminal.",
            }
        )
    if row["status"] != "pending":
        return render(
            {
                "mode": "error",
                "message": (
                    "That request has already been handled. Start again from your "
                    "terminal if you need a new key."
                ),
            }
        )

    org_name = await _organization_name(pool, session_user.get("organization_id"))
    return render(
        {
            "mode": "confirm",
            "device": row,
            "user_code": user_code,
            "organization_name": org_name,
        }
    )


@router.post("/device/decision", response_class=HTMLResponse)
async def decide_device_authorization(request: Request, pool=Depends(get_pool)):
    """Approve or deny a pending device request (session + CSRF required)."""
    form = await request.form()
    user_code = str(form.get("user_code") or "").strip()

    # If the session expired between the GET and this POST, send the user back
    # to the *approval* page (with their code) rather than to bare /login.
    next_url = "/api/auth/cli/device"
    if user_code:
        next_url = f"{next_url}?{urlencode({'user_code': user_code})}"
    session_user = await _session_user_or_login(request, pool, next_url=next_url)

    decision = str(form.get("decision") or "").strip().lower()
    _require_csrf(request, str(form.get(CSRF_FIELD_NAME) or ""))

    if decision not in ("approve", "deny"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown decision")
    if not user_code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing user_code")

    code_hash = _sha256_hex(_normalize_user_code(user_code))
    approver_id = str(session_user["id"])
    organization_id = session_user.get("organization_id")

    if decision == "approve":
        updated = await pool.fetchval(
            """
            UPDATE cli_device_codes
            SET status = 'approved', user_id = $2, organization_id = $3,
                approved_at = NOW()
            WHERE user_code_hash = $1 AND status = 'pending' AND expires_at > NOW()
            RETURNING id
            """,
            code_hash,
            approver_id,
            str(organization_id) if organization_id else None,
        )
        message = (
            "Access granted. You can return to your terminal — the CLI will "
            "finish signing in on its own."
            if updated
            else "That code is no longer pending (it expired or was already handled)."
        )
    else:
        updated = await pool.fetchval(
            """
            UPDATE cli_device_codes
            SET status = 'denied', user_id = $2, denied_at = NOW()
            WHERE user_code_hash = $1 AND status = 'pending' AND expires_at > NOW()
            RETURNING id
            """,
            code_hash,
            approver_id,
        )
        message = (
            "Access denied. The CLI will be told the request was not approved."
            if updated
            else "That code is no longer pending (it expired or was already handled)."
        )

    csrf_token = _csrf_for_request(request)
    response = _render(
        request,
        {
            "mode": "result",
            "message": message,
            "csrf_token": csrf_token,
            "csrf_field_name": CSRF_FIELD_NAME,
            "device": None,
            "organization_name": None,
            "user_code": user_code,
        },
    )
    _set_csrf_cookie(response, csrf_token)
    return response


# ── B3: device-flow token poll ─────────────────────────────────────────────


@router.post("/token")
async def poll_device_token(
    request: Request,
    body: DeviceTokenRequest,
    pool=Depends(get_pool),
):
    """Implement the RFC 8628 §3.5 polling state machine exactly."""
    rate = get_rate_limiter().check_rate_limit(f"cli-token:{get_client_ip(request)}")
    if not rate.allowed:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": "rate_limited"},
            headers=rate.headers,
        )

    code_hash = _sha256_hex(body.device_code.strip())
    row = await pool.fetchrow(
        """
        SELECT id, status, expires_at, last_polled_at, poll_interval_seconds,
               consumed_at, user_id, organization_id, device_name
        FROM cli_device_codes
        WHERE device_code_hash = $1
        """,
        code_hash,
    )
    if row is None:
        return _token_error("invalid_grant")
    if row["consumed_at"] is not None or row["status"] == "consumed":
        return _token_error("invalid_grant")

    now = datetime.now(timezone.utc)
    if row["expires_at"] <= now:
        return _token_error("expired_token")
    if row["status"] == "denied":
        return _token_error("access_denied")

    if row["status"] == "pending":
        elapsed = (now - row["last_polled_at"]).total_seconds()
        if elapsed < row["poll_interval_seconds"]:
            await pool.execute(
                """
                UPDATE cli_device_codes
                SET last_polled_at = NOW(),
                    poll_interval_seconds = LEAST(poll_interval_seconds + 5, 60)
                WHERE id = $1
                """,
                row["id"],
            )
            return _token_error("slow_down")
        await pool.execute(
            "UPDATE cli_device_codes SET last_polled_at = NOW() WHERE id = $1",
            row["id"],
        )
        return _token_error("authorization_pending")

    # status == 'approved': consume exactly once, atomically. Two concurrent
    # polls race on this UPDATE; only one row is returned, and only that
    # caller mints a key.
    consumed = await pool.fetchrow(
        """
        UPDATE cli_device_codes
        SET status = 'consumed', consumed_at = NOW()
        WHERE device_code_hash = $1
          AND status = 'approved'
          AND consumed_at IS NULL
          AND expires_at > NOW()
        RETURNING user_id, organization_id, device_name
        """,
        code_hash,
    )
    if consumed is None:
        return _token_error("invalid_grant")

    plaintext, record = await _mint_cli_key(
        pool,
        consumed["user_id"],
        consumed["organization_id"],
        consumed["device_name"],
    )
    return _key_response(plaintext, record)


# ── B4: PKCE loopback authorize ────────────────────────────────────────────


@router.get("/pkce/authorize")
async def pkce_authorize(request: Request, pool=Depends(get_pool)):
    """Issue an authorization code to an already-signed-in loopback client."""
    params = request.query_params

    # Validation that must never produce a redirect happens first.
    redirect_uri = params.get("redirect_uri") or ""
    _require_loopback_redirect(redirect_uri)

    method = (params.get("code_challenge_method") or "")
    challenge = (params.get("code_challenge") or "").strip()
    if method.lower() == "plain":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PKCE challenge method 'plain' is not supported; use S256",
        )
    if method != "S256" or not challenge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="code_challenge with code_challenge_method=S256 is required",
        )

    token = request.cookies.get(SESSION_COOKIE_NAME)
    user = await validate_session(pool, token) if token else None
    if user is None:
        next_path = request.url.path
        if request.url.query:
            next_path = f"{next_path}?{request.url.query}"
        return RedirectResponse(
            url=f"/login?next={quote(next_path, safe='')}", status_code=303
        )

    application_name = (
        params.get("application_name")
        or params.get("client_name")
        or "lucent-cli"
    )[:200]
    device_name = (params.get("device_name") or "").strip()[:200] or "unknown-device"

    code = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=PKCE_CODE_TTL_MINUTES)
    await pool.execute(
        """
        INSERT INTO cli_pkce_codes
            (code_hash, code_challenge, code_challenge_method, redirect_uri,
             application_name, device_name, user_id, organization_id, expires_at)
        VALUES ($1, $2, 'S256', $3, $4, $5, $6, $7, $8)
        """,
        _sha256_hex(code),
        challenge,
        redirect_uri,
        application_name,
        device_name,
        str(user["id"]),
        str(user["organization_id"]) if user.get("organization_id") else None,
        expires_at,
    )

    location = _append_query(
        redirect_uri,
        {"code": code, "state": params.get("state")},
    )
    return RedirectResponse(url=location, status_code=302)


# ── B5: PKCE code exchange ─────────────────────────────────────────────────


@router.post("/pkce/exchange")
async def pkce_exchange(body: PkceExchangeRequest, pool=Depends(get_pool)):
    """Verify the S256 challenge and consume the code exactly once."""
    verifier = body.code_verifier
    if not (43 <= len(verifier) <= 128):
        return _token_error("invalid_grant", "code_verifier length is invalid")

    try:
        expected_challenge = _s256(verifier)
    except UnicodeEncodeError:
        return _token_error("invalid_grant", "code_verifier is not valid")

    code_hash = _sha256_hex(body.code.strip())
    row = await pool.fetchrow(
        """
        SELECT id, code_challenge, redirect_uri, user_id, organization_id,
               device_name, expires_at, consumed_at
        FROM cli_pkce_codes
        WHERE code_hash = $1
        """,
        code_hash,
    )
    if row is None or row["consumed_at"] is not None:
        return _token_error("invalid_grant")
    if row["expires_at"] <= datetime.now(timezone.utc):
        return _token_error("expired_token")
    if body.redirect_uri is not None and body.redirect_uri != row["redirect_uri"]:
        return _token_error("invalid_grant", "redirect_uri does not match")

    # Constant-time: a timing side channel here would leak challenge bytes.
    if not hmac.compare_digest(expected_challenge, row["code_challenge"]):
        return _token_error("invalid_grant", "PKCE verification failed")

    # Single-use latch. The challenge check above is a plain read; the UPDATE
    # is the serialization point, so a concurrent second exchange cannot both
    # succeed.
    consumed = await pool.fetchrow(
        """
        UPDATE cli_pkce_codes
        SET consumed_at = NOW()
        WHERE code_hash = $1 AND consumed_at IS NULL AND expires_at > NOW()
        RETURNING user_id, organization_id, device_name
        """,
        code_hash,
    )
    if consumed is None:
        return _token_error("invalid_grant")

    plaintext, record = await _mint_cli_key(
        pool,
        consumed["user_id"],
        consumed["organization_id"],
        consumed["device_name"],
    )
    return _key_response(plaintext, record)


# ── Self-revoke (`auth logout`) ───────────────────────────────────────────


class CliRevokeResponse(BaseModel):
    """What was revoked. Never the credential or its hash."""

    revoked: bool
    key_id: str
    status: str


@router.post("/revoke", response_model=CliRevokeResponse)
async def revoke_cli_key(
    user: AuthenticatedUser,
    pool=Depends(get_pool),
) -> CliRevokeResponse:
    """Revoke the ``cli`` key presented in the Authorization header.

    This is ``auth logout``: the client authenticates *with the key it wants
    to destroy* and gets back a record of what was revoked. Authentication is
    the ordinary API-key path (``get_current_user``), so the request is also
    subject to ``CLI_ALLOWED_ROUTES`` — ``POST /api/auth/cli/revoke`` is
    admitted there for exactly this call.

    Authorization is deliberately narrow: only a key whose scopes contain
    ``cli`` may use this endpoint. A general read+write or admin key is
    refused, so this route is not a general-purpose self-destruct button
    reachable through a CLI allowlist.

    Already-revoked keys: ``ApiKeyRepository.verify`` excludes revoked rows,
    so a repeat call with the same key is rejected with 401 at authentication
    before this handler runs — there is no live credential left to revoke, and
    the handler can never see it. Clients must treat a 401 from logout as
    "already logged out", not as a sign-in failure. The ``revoked=false``
    branch below only covers the narrow race where the row was revoked between
    verification and the UPDATE; it is still a 200 because the desired end
    state holds.
    """
    if user.auth_method != "api_key" or user.api_key_id is None:
        # Defensive: a session reaching a key-revocation route cannot name the
        # key to revoke. The dependency normally makes this unreachable.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="CLI revocation requires the API key being revoked",
        )
    if "cli" not in (user.api_key_scopes or []):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a cli-scoped key may be revoked through this endpoint",
        )

    revoked = await ApiKeyRepository(pool).revoke(
        user.api_key_id,
        user.id,
        organization_id=user.organization_id,
    )
    return CliRevokeResponse(
        revoked=revoked,
        key_id=str(user.api_key_id),
        status="revoked" if revoked else "already_revoked",
    )
