"""Sandbox compute-limit administration (web UI).

Server-rendered like the rest of ``/settings``. The page has three layers:

* **This month** — the organization's calendar-month consumption in CPU-hours,
  the interval count and wall-clock sandbox hours behind it, the effective
  organization-wide ceiling (policy limit plus unexpired grants), and the reset
  instant in the configured timezone.
* **Policies and assignments** — a policy is one monthly CPU-hour budget; an
  assignment binds it to the whole organization (a shared pool) or to one
  person (a per-person pool). Several can apply at once and the tightest wins.
* **Grants** — an auditable, self-expiring extra allowance on top of the
  applicable limit.

Consumption is read live from the usage ledger, never from a counter. Rows the
ledger could not attribute to a person still count toward the organization
total, so the page says that explicitly and never presents a per-user figure as
complete. Every write invalidates the admission cache; the daemon runs in a
separate process and picks the change up when its TTL expires.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from urllib.parse import quote_plus
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from lucent.db import UserRepository, get_pool
from lucent.db.resource_usage import ResourceUsageRepository
from lucent.db.sandbox_quota import (
    ENFORCEMENT_MODES,
    PRINCIPAL_ORG,
    PRINCIPAL_USER,
    SCOPE_GLOBAL,
    SCOPE_MODES,
    SandboxQuotaRepository,
    month_window,
    validate_month_timezone,
)
from lucent.rbac import is_admin_role
from lucent.settings import (
    sandbox_limits_enabled,
    sandbox_limits_month_timezone,
    sandbox_limits_warn_percent,
)

from ._shared import _check_csrf, get_user_context, templates

logger = logging.getLogger(__name__)

router = APIRouter()

DEFAULT_ENFORCEMENT_MODE = "block_new"


async def _require_admin(request: Request):
    """Admin gate identical to the token-limits page."""
    user = await get_user_context(request)
    role_val = user.role.value if hasattr(user.role, "value") else str(user.role)
    if not is_admin_role(role_val):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def _redirect(
    success: str | None = None,
    error: str | None = None,
    *,
    anchor: str | None = None,
) -> RedirectResponse:
    params: list[str] = []
    if success:
        params.append(f"success={quote_plus(success)}")
    if error:
        params.append(f"error={quote_plus(error)}")
    suffix = f"?{'&'.join(params)}" if params else ""
    fragment = f"#{anchor}" if anchor else ""
    return RedirectResponse(
        url=f"/settings/sandbox-limits{suffix}{fragment}", status_code=303
    )


def _resolve_timezone(name: str | None) -> tuple[str, ZoneInfo]:
    """A valid zone name plus its ``ZoneInfo``; UTC when the name is unknown.

    Policy rows are validated before they are written, but the runtime default
    comes from a free-text setting, so a bad value must degrade the page rather
    than 500 it.
    """
    try:
        zone = validate_month_timezone(name)
        return str(zone.key), zone
    except ValueError:
        return "UTC", ZoneInfo("UTC")


def _format_instant(value: datetime | None, zone: ZoneInfo) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def _primary_timezone(policies: list[dict], runtime_tz: str) -> str:
    """The timezone that describes the headline figures.

    The tightest enabled policy's calendar boundary is the one that resets
    first, so its month is the most useful frame; with no policy, the runtime
    default is the configured timezone.
    """
    enabled = [policy for policy in policies if policy.get("enabled")]
    if not enabled:
        return runtime_tz
    tightest = min(enabled, key=lambda policy: float(policy["monthly_cpu_hours_limit"]))
    return str(tightest.get("month_timezone") or runtime_tz)


def _org_ceiling(
    policies: list[dict], assignments: list[dict], grants_total: float
) -> tuple[float | None, str]:
    """The organization-wide ceiling and how it was derived.

    Only a ``global`` policy assigned to the organization is a shared pool; a
    per-person policy cannot be compared with the organization's total usage,
    so it yields no single number. ``uncapped`` means there are no enabled
    policies at all — the inert default install.
    """
    org_policy_ids = {
        str(assignment["policy_id"])
        for assignment in assignments
        if assignment["principal_type"] == PRINCIPAL_ORG
    }
    shared_limits = [
        float(policy["monthly_cpu_hours_limit"])
        for policy in policies
        if policy.get("enabled")
        and policy["scope_mode"] == SCOPE_GLOBAL
        and str(policy["id"]) in org_policy_ids
    ]
    if shared_limits:
        return min(shared_limits) + grants_total, "shared"
    if any(policy.get("enabled") for policy in policies):
        return None, "per_person"
    return None, "uncapped"


def _parse_limit(raw: str | None) -> tuple[float | None, str | None]:
    text = str(raw or "").strip().replace(",", "").replace("_", "")
    if not text:
        return None, "A monthly CPU-hours limit is required"
    try:
        value = float(text)
    except ValueError:
        return None, "Monthly CPU-hours must be a number"
    if value < 0:
        return None, "Monthly CPU-hours cannot be negative"
    return value, None


def _parse_warn(raw: str | None) -> tuple[int | None, str | None]:
    text = str(raw or "").strip()
    if not text:
        return None, None
    try:
        value = int(text)
    except ValueError:
        return None, "Warn percent must be a whole number"
    if not 1 <= value <= 100:
        return None, "Warn percent must be between 1 and 100"
    return value, None


def _parse_expiry(raw: str | None, zone: ZoneInfo) -> tuple[datetime | None, str | None]:
    text = str(raw or "").strip()
    if not text:
        return None, "Pick an expiry date and time"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None, "Pick a valid expiry date and time"
    if value.tzinfo is None:
        value = value.replace(tzinfo=zone)
    return value.astimezone(UTC), None


async def _resolve_principal(
    pool, org_id: str, raw: str | None
) -> tuple[str | None, str | None, str | None]:
    """Turn one select value into an org or in-organization user principal.

    The user id is re-checked against the organization rather than trusted from
    the form, so an id from another tenant can never be assigned. ``""`` means
    "leave unassigned", which the caller treats as a deliberate no-op.
    """
    value = str(raw or "").strip()
    if not value:
        return None, None, None
    if value == PRINCIPAL_ORG:
        return PRINCIPAL_ORG, None, None
    try:
        principal_uuid = UUID(value)
    except ValueError:
        return None, None, "Pick a person or the whole organization"
    users = await UserRepository(pool).get_by_organization(UUID(org_id))
    if not any(str(user["id"]) == str(principal_uuid) for user in users):
        return None, None, "That person is not in this organization"
    return PRINCIPAL_USER, str(principal_uuid), None


async def _policy_or_404(repo: SandboxQuotaRepository, policy_id: str, org_id: str):
    policy = await repo.get_policy(policy_id, organization_id=org_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Policy not found")
    return policy


@router.get("/sandbox-limits", response_class=HTMLResponse)
async def sandbox_limits_page(request: Request):
    """The sandbox limits settings page: usage, policies, assignments, grants."""
    user = await _require_admin(request)
    if not user.organization_id:
        raise HTTPException(status_code=403, detail="An organization is required")
    org_id = str(user.organization_id)
    pool = await get_pool()
    repo = SandboxQuotaRepository(pool)

    policies = await repo.list_policies(org_id)
    assignments = await repo.list_assignments(org_id)
    grants = await repo.list_grants(org_id, active_only=True)
    users = await UserRepository(pool).get_by_organization(UUID(org_id))

    runtime_tz = sandbox_limits_month_timezone(organization_id=org_id)
    tz_name, zone = _resolve_timezone(_primary_timezone(policies, runtime_tz))

    org_usage = await repo.usage_for_month(org_id, None, SCOPE_GLOBAL, tz_name)
    grants_total = sum(float(grant["cpu_hours"] or 0) for grant in grants)
    org_limit, limit_kind = _org_ceiling(policies, assignments, grants_total)
    percent: float | None = None
    if org_limit is not None:
        percent = (
            100.0 if org_limit <= 0
            else round((org_usage.cpu_hours / org_limit) * 100.0, 1)
        )

    # Per-source breakdown. Reporting only: a failure must not hide the policies.
    month_start, month_end = month_window(datetime.now(UTC), tz_name)
    by_source: list[dict] = []
    try:
        totals = await ResourceUsageRepository(pool).totals_for_organization(
            org_id, starts_at=month_start, ends_at=month_end
        )
        for row in totals.get("by_source", []):
            by_source.append(
                {
                    "source": str(row.get("source") or "unknown"),
                    "cpu_hours": float(row.get("cpu_seconds") or 0) / 3600.0,
                    "sandbox_hours": float(row.get("duration_seconds") or 0) / 3600.0,
                    "intervals": int(row.get("intervals") or 0),
                }
            )
    except Exception:
        logger.warning("Sandbox usage source breakdown failed", exc_info=True)

    user_labels = {
        str(member["id"]): (
            member.get("display_name") or member.get("email") or str(member["id"])
        )
        for member in users
    }
    assignments_by_policy: dict[str, list[dict]] = {}
    for assignment in assignments:
        item = dict(assignment)
        if item["principal_type"] == PRINCIPAL_ORG:
            item["label"] = "Everyone in the organization"
        else:
            item["label"] = user_labels.get(
                str(item["principal_id"]), str(item["principal_id"])
            )
        assignments_by_policy.setdefault(str(item["policy_id"]), []).append(item)

    grant_rows = [
        {
            **grant,
            "cpu_hours": float(grant["cpu_hours"] or 0),
            "expires_display": _format_instant(grant["expires_at"], zone),
        }
        for grant in grants
    ]

    policy_rows: list[dict] = []
    for policy in policies:
        policy_tz_name, policy_zone = _resolve_timezone(policy.get("month_timezone"))
        _, policy_reset = month_window(datetime.now(UTC), policy_tz_name)
        policy_rows.append(
            {
                **policy,
                "assignments": assignments_by_policy.get(str(policy["id"]), []),
                "resets_display": _format_instant(policy_reset, policy_zone),
                "monthly_cpu_hours_limit": float(policy["monthly_cpu_hours_limit"]),
            }
        )

    # The default expiry lands on this month's reset, so a grant covers the
    # rest of the current budget period unless the admin changes it.
    default_expiry = org_usage.resets_at or datetime.now(UTC)
    if default_expiry.tzinfo is None:
        default_expiry = default_expiry.replace(tzinfo=UTC)

    return templates.TemplateResponse(
        request,
        "sandbox_limits.html",
        {
            "user": user,
            "policies": policy_rows,
            "users": users,
            "grants": grant_rows,
            "grants_total": grants_total,
            "by_source": by_source,
            "org_usage": org_usage,
            "org_limit": org_limit,
            "limit_kind": limit_kind,
            "percent": percent,
            "tz_name": tz_name,
            "reset_display": _format_instant(org_usage.resets_at, zone),
            "default_grant_expiry": default_expiry.astimezone(zone).strftime(
                "%Y-%m-%dT%H:%M"
            ),
            "enforcement_enabled": sandbox_limits_enabled(organization_id=org_id),
            "has_user_scope": await repo.has_user_scoped_policies(org_id),
            "enforcement_modes": ENFORCEMENT_MODES,
            "scope_modes": SCOPE_MODES,
            "warn_default": sandbox_limits_warn_percent(organization_id=org_id),
            "csrf_token": request.cookies.get("lucent_csrf", ""),
            "success": request.query_params.get("success"),
            "error": request.query_params.get("error"),
        },
    )


@router.post("/sandbox-limits/create")
async def create_policy(
    request: Request,
    monthly_cpu_hours_limit: str = Form(""),
    scope_mode: str = Form(SCOPE_GLOBAL),
    enforcement_mode: str = Form(DEFAULT_ENFORCEMENT_MODE),
    warn_percent: str = Form(""),
    month_timezone: str = Form("UTC"),
    assign_principal: str = Form(""),
):
    await _check_csrf(request)
    user = await _require_admin(request)
    if not user.organization_id:
        raise HTTPException(status_code=403, detail="An organization is required")
    org_id = str(user.organization_id)
    pool = await get_pool()

    limit, error = _parse_limit(monthly_cpu_hours_limit)
    if error:
        return _redirect(error=error)
    if scope_mode not in SCOPE_MODES:
        return _redirect(error="Choose a valid pool scope")
    if enforcement_mode not in ENFORCEMENT_MODES:
        return _redirect(error="Choose a valid enforcement mode")
    warn, error = _parse_warn(warn_percent)
    if error:
        return _redirect(error=error)
    try:
        tz_name = str(validate_month_timezone(month_timezone).key)
    except ValueError:
        return _redirect(error="Unknown month timezone")
    principal_type, principal_id, error = await _resolve_principal(
        pool, org_id, assign_principal
    )
    if error:
        return _redirect(error=error)

    repo = SandboxQuotaRepository(pool)
    try:
        policy = await repo.create_policy(
            org_id,
            monthly_cpu_hours_limit=float(limit),
            scope_mode=scope_mode,
            enforcement_mode=enforcement_mode,
            warn_percent=warn,
            month_timezone=tz_name,
            enabled=True,
        )
    except Exception:
        logger.warning("Sandbox quota policy creation failed", exc_info=True)
        return _redirect(error="Could not create the policy")

    if principal_type:
        await repo.assign(
            policy["id"],
            organization_id=org_id,
            principal_type=principal_type,
            principal_id=principal_id,
        )
    return _redirect(
        success=f"Policy for {float(limit):g} CPU-hours per month created",
        anchor="policies",
    )


@router.post("/sandbox-limits/{policy_id}/update")
async def update_policy(
    request: Request,
    policy_id: str,
    monthly_cpu_hours_limit: str = Form(""),
    scope_mode: str = Form(SCOPE_GLOBAL),
    enforcement_mode: str = Form(DEFAULT_ENFORCEMENT_MODE),
    warn_percent: str = Form(""),
    month_timezone: str = Form("UTC"),
    is_enabled: str = Form(""),
):
    await _check_csrf(request)
    user = await _require_admin(request)
    org_id = str(user.organization_id)
    pool = await get_pool()

    limit, error = _parse_limit(monthly_cpu_hours_limit)
    if error:
        return _redirect(error=error)
    if scope_mode not in SCOPE_MODES:
        return _redirect(error="Choose a valid pool scope")
    if enforcement_mode not in ENFORCEMENT_MODES:
        return _redirect(error="Choose a valid enforcement mode")
    warn, error = _parse_warn(warn_percent)
    if error:
        return _redirect(error=error)
    try:
        tz_name = str(validate_month_timezone(month_timezone).key)
    except ValueError:
        return _redirect(error="Unknown month timezone")

    repo = SandboxQuotaRepository(pool)
    await _policy_or_404(repo, policy_id, org_id)
    updated = await repo.update_policy(
        policy_id,
        organization_id=org_id,
        monthly_cpu_hours_limit=float(limit),
        scope_mode=scope_mode,
        enforcement_mode=enforcement_mode,
        warn_percent=warn,
        month_timezone=tz_name,
        enabled=str(is_enabled).strip().lower() in ("on", "true", "1", "yes"),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    return _redirect(success="Policy saved", anchor="policies")


@router.post("/sandbox-limits/{policy_id}/delete")
async def delete_policy(request: Request, policy_id: str):
    await _check_csrf(request)
    user = await _require_admin(request)
    org_id = str(user.organization_id)
    pool = await get_pool()
    repo = SandboxQuotaRepository(pool)
    await _policy_or_404(repo, policy_id, org_id)
    if not await repo.delete_policy(policy_id, organization_id=org_id):
        raise HTTPException(status_code=404, detail="Policy not found")
    return _redirect(success="Policy deleted", anchor="policies")


@router.post("/sandbox-limits/{policy_id}/assign")
async def assign_policy(
    request: Request,
    policy_id: str,
    principal: str = Form(""),
):
    await _check_csrf(request)
    user = await _require_admin(request)
    org_id = str(user.organization_id)
    pool = await get_pool()
    repo = SandboxQuotaRepository(pool)
    await _policy_or_404(repo, policy_id, org_id)

    principal_type, principal_id, error = await _resolve_principal(
        pool, org_id, principal
    )
    if error:
        return _redirect(error=error, anchor="policies")
    if principal_type is None:
        return _redirect(
            error="Pick a person or the whole organization", anchor="policies"
        )
    await repo.assign(
        policy_id,
        organization_id=org_id,
        principal_type=principal_type,
        principal_id=principal_id,
    )
    return _redirect(success="Assignment added", anchor="policies")


@router.post("/sandbox-limits/{policy_id}/assignments/{assignment_id}/remove")
async def remove_assignment(request: Request, policy_id: str, assignment_id: str):
    await _check_csrf(request)
    user = await _require_admin(request)
    org_id = str(user.organization_id)
    pool = await get_pool()
    repo = SandboxQuotaRepository(pool)
    await _policy_or_404(repo, policy_id, org_id)
    if not await repo.unassign(assignment_id, organization_id=org_id):
        raise HTTPException(status_code=404, detail="Assignment not found")
    return _redirect(success="Assignment removed", anchor="policies")


@router.post("/sandbox-limits/grants")
async def add_grant(
    request: Request,
    cpu_hours: str = Form(""),
    expires_at: str = Form(""),
    reason: str = Form(""),
):
    await _check_csrf(request)
    user = await _require_admin(request)
    if not user.organization_id:
        raise HTTPException(status_code=403, detail="An organization is required")
    org_id = str(user.organization_id)
    pool = await get_pool()

    text = str(cpu_hours or "").strip().replace(",", "")
    try:
        hours = float(text)
    except ValueError:
        return _redirect(error="Grant CPU-hours must be a number", anchor="grants")
    if hours <= 0:
        return _redirect(
            error="A grant must be a positive number of CPU-hours", anchor="grants"
        )
    reason_text = str(reason or "").strip()
    if not reason_text:
        return _redirect(error="A grant needs a reason", anchor="grants")

    repo = SandboxQuotaRepository(pool)
    # Parse the expiry in the same timezone the page displays it in, so a typed
    # local instant is stored as that instant rather than shifted by the gap
    # between the policy's calendar and the runtime default.
    policies = await repo.list_policies(org_id)
    _, zone = _resolve_timezone(
        _primary_timezone(policies, sandbox_limits_month_timezone(organization_id=org_id))
    )
    expiry, error = _parse_expiry(expires_at, zone)
    if error:
        return _redirect(error=error, anchor="grants")

    try:
        await repo.create_grant(
            org_id,
            cpu_hours=hours,
            expires_at=expiry,
            reason=reason_text[:1000],
            created_by=user.id,
        )
    except Exception:
        logger.warning("Sandbox quota grant creation failed", exc_info=True)
        return _redirect(error="Could not add the grant", anchor="grants")
    return _redirect(
        success=f"Grant of {hours:g} CPU-hours added", anchor="grants"
    )
