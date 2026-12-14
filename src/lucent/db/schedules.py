"""Repository for scheduled tasks.

Supports one-time, interval, and cron schedules.
Each run creates a tracked request for full lineage.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Final
from uuid import UUID
from zoneinfo import ZoneInfo

from asyncpg import Pool

from lucent.db.pool import (
    AuthorizedDatabasePool,
    AuthTablePolicy,
    get_authorized_pool_for_user,
    runner_guc_preamble,
    scoped_acquire,
    tenant_guc_scrub,
)
from lucent.secrets.utils import validate_sandbox_config_references

ALLOWED_SCHEDULE_COLUMNS = frozenset(
    {
        "title",
        "description",
        "enabled",
        "agent_type",
        "model",
        "reasoning_effort",
        "prompt",
        "task_template",
        "sandbox_config",
        "sandbox_template_id",
        "schedule_type",
        "cron_expression",
        "interval_seconds",
        "next_run_at",
        "timezone",
        "max_runs",
        "expires_at",
        "trigger_type",
        "trigger_config",
        "request_template",
        "actions",
        "review_instructions",
        "webhook_secret_hash",
        "webhook_last_received_at",
    }
)

WORKFLOW_TRIGGER_TYPES = frozenset({"schedule", "manual", "webhook", "integration_event"})
TIME_BASED_SCHEDULE_TYPES = frozenset({"once", "interval", "cron"})
WORKFLOW_SCHEDULE_TYPES = TIME_BASED_SCHEDULE_TYPES | frozenset(
    {"manual", "webhook", "integration_event"}
)

SYSTEM_SCHEDULE_PROTECTION_MSG = (
    "Built-in system schedules cannot be modified by the daemon. "
    "Update the on-disk source file instead."
)


class WorkflowScopeError(PermissionError):
    """Raised when a workflow query is attempted without a user scope.

    Owner scoping on workflows is fail-closed: an operation that cannot name
    the user it acts for must not fall back to an organization-wide query.
    """


def is_valid_uuid(value: object) -> bool:
    """Cheap shape check so a malformed id cannot reach a ``::uuid`` cast.

    A workflow id that is not a UUID can only match nothing, so it must be
    treated exactly like a nonexistent id — ``None``/``False``/the same
    not-found error — rather than surfacing an asyncpg cast error (a 500) that
    both leaks that the value was parsed and distinguishes malformed input from
    a real miss. Mirrors ``lucent.services.entitlements._is_uuid``: a policy
    question must not become a 500.
    """
    try:
        UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return False
    return True



def resolve_workflow_user_scope(user_id: str | None = None) -> str:
    """Return the owner a workflow operation runs as, or raise.

    Precedence:

    1. an explicit ``user_id`` argument,
    2. the request-scoped authenticated principal
       (``lucent.auth.get_current_user``, set by the API/web/MCP entry points
       and by impersonation),
    3. otherwise :class:`WorkflowScopeError`.

    There is deliberately no organization-wide fallback. A caller that cannot
    establish a user scope fails closed rather than reading or writing another
    user's workflow. Background/system paths that legitimately span users use a
    separate, explicitly named system-plane method instead of this helper.
    """
    if user_id is not None and str(user_id).strip():
        return str(user_id)
    # Imported lazily: ``lucent.auth`` imports ``lucent.db`` at module load, so
    # a top-level import here would create a package import cycle.
    from lucent.auth import get_current_user

    current = get_current_user()
    if current and current.get("id"):
        return str(current["id"])
    raise WorkflowScopeError(
        "Workflow query refused: no user scope on this path. Pass user_id= "
        "explicitly, or run inside an authenticated request. Workflow reads, "
        "writes and triggers are never widened to the whole organization."
    )


# ── Clearance-driven usage reads ──────────────────────────────────────────
#
# Schedules follow the definitions/sandbox pattern: *use* (a user listing or
# opening their own workflows, triggering, attaching) is clearance-driven and
# default-deny — ownership (123) and explicit user/group grants live in
# auth_clearances. A plain pool is fail-closed. Every principal, including an
# admin/owner, reads only the rows it owns (`user_id` == caller) on the
# owner-scoped path; there is no org-wide management widening. System-plane
# enumeration is the explicitly named `get_due_server_system_schedules`.

SCHEDULE_AUTH_POLICY: Final[AuthTablePolicy] = AuthTablePolicy(
    "schedules", direct_columns=()
)


async def get_authorized_schedules_pool(
    pool: Pool, user: dict[str, Any], required_clearance: str = "read"
) -> AuthorizedDatabasePool:
    """Authorized pool for schedule usage reads as this principal."""
    return await get_authorized_pool_for_user(
        pool, user, SCHEDULE_AUTH_POLICY, required_clearance
    )


def webhook_secret_hash(secret: str | None) -> str | None:
    """Hash a workflow webhook secret for storage.

    This is not meant to be password-grade key stretching; webhook tokens are
    generated/user-provided high-entropy shared secrets and only need a
    non-reversible comparison value in the workflow row.
    """
    secret = (secret or "").strip()
    if not secret:
        return None
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


#: Minimum length for a workflow webhook shared secret.
#:
#: The webhook endpoint is unauthenticated and reachable from anywhere, so the
#: secret is the only credential. A short secret is brute-forceable offline from
#: a single captured hash and online against this endpoint, and the sha256 (not
#: a KDF) comparison gives an attacker no work factor to pay. 32 chars is the
#: length of the recommended ``secrets.token_urlsafe(24)`` output.
MIN_WEBHOOK_SECRET_LENGTH = 32


def validate_webhook_secret(secret: str | None) -> str:
    """Validate a webhook secret's strength, returning the trimmed value.

    Raises:
        ValueError: when the secret is missing, too short, or trivially weak.
    """
    value = (secret or "").strip()
    if not value:
        raise ValueError("A webhook secret is required")
    if len(value) < MIN_WEBHOOK_SECRET_LENGTH:
        raise ValueError(
            f"Webhook secret must be at least {MIN_WEBHOOK_SECRET_LENGTH} "
            f"characters (got {len(value)}). Generate one with "
            "`python -c 'import secrets; print(secrets.token_urlsafe(24))'`."
        )
    if len(set(value)) < 8:
        raise ValueError(
            "Webhook secret has too little entropy; use a random value rather "
            "than a repeated or sequential pattern."
        )
    return value


def verify_webhook_secret(secret: str | None, stored_hash: str | None) -> bool:
    """Constant-time verification for generic workflow webhooks."""
    if not stored_hash:
        return False
    candidate = webhook_secret_hash(secret)
    return bool(candidate and hmac.compare_digest(candidate, stored_hash))


def _parse_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default
    return value


def _json_object(value: Any, default: dict | None = None) -> dict:
    parsed = _parse_json(value, default or {})
    return parsed if isinstance(parsed, dict) else (default or {})


def _json_array(value: Any) -> list:
    parsed = _parse_json(value, [])
    return parsed if isinstance(parsed, list) else []


def _jsonb_param(value: Any, *, default: Any = None) -> str | None:
    """Serialize a Python value for JSONB parameters while preserving NULL."""
    if value is None:
        if default is None:
            return None
        value = default
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _derive_trigger_type(schedule_type: str, trigger_type: str | None = None) -> str:
    trigger = (trigger_type or "").strip() or None
    if trigger:
        if trigger not in WORKFLOW_TRIGGER_TYPES:
            raise ValueError(
                f"Invalid trigger_type '{trigger}'. Must be one of: "
                f"{', '.join(sorted(WORKFLOW_TRIGGER_TYPES))}"
            )
        return trigger
    if schedule_type in {"manual", "webhook", "integration_event"}:
        return schedule_type
    return "schedule"


def _default_trigger_config(
    *,
    trigger_type: str,
    schedule_type: str,
    cron_expression: str | None = None,
    interval_seconds: int | None = None,
    timezone_str: str = "UTC",
    max_runs: int | None = None,
    expires_at: datetime | None = None,
    existing: dict | None = None,
) -> dict:
    config = dict(existing or {})
    if trigger_type == "schedule":
        config.setdefault("schedule_type", schedule_type)
        if cron_expression:
            config.setdefault("cron_expression", cron_expression)
        if interval_seconds:
            config.setdefault("interval_seconds", interval_seconds)
        if timezone_str:
            config.setdefault("timezone", timezone_str)
        if max_runs:
            config.setdefault("max_runs", max_runs)
        if expires_at:
            config.setdefault("expires_at", expires_at.isoformat())
    elif trigger_type == "webhook":
        config.setdefault("auth", "shared_secret")
        config.setdefault("allow_concurrent", True)
    elif trigger_type == "manual":
        config.setdefault("allow_concurrent", True)
    elif trigger_type == "integration_event":
        config.setdefault("allow_concurrent", True)
    return config


def _default_request_template(
    *,
    title: str,
    description: str = "",
    trigger_type: str = "schedule",
    existing: dict | None = None,
) -> dict:
    template = dict(existing or {})
    default_prefix = "[Scheduled]" if trigger_type == "schedule" else "[Workflow]"
    template.setdefault("title_prefix", default_prefix)
    template.setdefault("title", title)
    template.setdefault("description", description or "")
    return template


def _default_workflow_action(
    *,
    title: str,
    description: str = "",
    agent_type: str = "code",
    model: str | None = None,
    reasoning_effort: str | None = None,
    task_template: dict | None = None,
    prompt: str = "",
    sandbox_config: dict | str | None = None,
    sandbox_template_id: str | None = None,
) -> dict:
    template = _json_object(task_template)
    action_title = str(template.get("title") or title)
    action_description = str(
        prompt
        or template.get("description")
        or description
        or "Run this workflow action and record any user-visible outputs."
    )
    action = {
        "action_type": "task",
        "title": action_title,
        "description": action_description,
        "agent_type": agent_type or "code",
        "model": model,
        "reasoning_effort": reasoning_effort,
        "sequence_order": 0,
    }
    if sandbox_template_id:
        action["sandbox_template_id"] = sandbox_template_id
    if sandbox_config:
        action["sandbox_config"] = (
            _json_object(sandbox_config)
            if isinstance(sandbox_config, str)
            else sandbox_config
        )
    return {k: v for k, v in action.items() if v is not None}


def workflow_actions_for_schedule(sched: dict) -> list[dict]:
    """Return normalized task actions for a schedule/workflow row.
    """
    from lucent.task_kinds import UnknownTaskKindError, resolve_task_kind

    actions = _json_array(sched.get("actions"))
    normalized: list[dict] = []
    for idx, raw in enumerate(actions):
        if not isinstance(raw, dict):
            continue
        action = dict(raw)
        action.setdefault("action_type", "task")
        action.setdefault("title", sched.get("title") or f"Action {idx + 1}")
        action.setdefault(
            "description",
            action.get("prompt")
            or action.get("instructions")
            or sched.get("prompt")
            or sched.get("description")
            or "Run this workflow action and record any user-visible outputs.",
        )
        # Only an agent-kind action owns an agent_type. Stamping the schedule's
        # agent_type onto a script/decision/fusion action re-creates the field
        # the kind does not have, which is how a script step came back reading
        # as an agent ("lucent") everywhere downstream.
        try:
            action_kind = resolve_task_kind(
                kind=action.get("task_kind"),
                agent_type=action.get("agent_type"),
                decision_config=action.get("decision_config"),
                fusion_config=action.get("fusion_config"),
            )
        except UnknownTaskKindError:
            # An unrecognized explicit kind must not break the read; fall back
            # to the historical agent default.
            action_kind = "agent"
        if action_kind == "agent":
            action.setdefault("agent_type", sched.get("agent_type") or "code")
        action.setdefault("sequence_order", idx)
        normalized.append(action)

    if normalized:
        return normalized
    return [
        _default_workflow_action(
            title=sched.get("title") or "Workflow action",
            description=sched.get("description") or "",
            agent_type=sched.get("agent_type") or "code",
            model=sched.get("model"),
            reasoning_effort=sched.get("reasoning_effort"),
            task_template=_json_object(sched.get("task_template")),
            prompt=sched.get("prompt") or "",
            sandbox_config=sched.get("sandbox_config"),
            sandbox_template_id=str(sched["sandbox_template_id"])
            if sched.get("sandbox_template_id")
            else None,
        )
    ]


async def validate_task_action_kinds(
    actions: list[dict],
    *,
    pool,
    organization_id: str,
    user_id: str,
    schedule_sandbox_template_id: str | None = None,
) -> None:
    """Refuse stored workflow task actions whose kind cannot run as authored.

    An action's payload lives verbatim in ``schedules.actions`` (JSONB), and a
    workflow can fire long after it was saved. So every *requirement* a kind
    carries — a resolvable approved template, an organization capability — is
    checked here, at save time, instead of failing a run later.

    Script payload validation is delegated to
    :func:`lucent.script_tasks.validate_script_task`, the same validator
    :meth:`lucent.db.requests.RequestRepository.create_task` uses, so the
    authoring answer and the creation answer cannot drift. A gate
    specification in an action's ``output_contract`` is checked by the same
    helper the repository uses, for the same reason.

    Raises ``ValueError`` naming what is missing; every authoring caller maps
    that to its own error envelope (HTTP 4xx, MCP ``{"error": ...}``).
    """
    from lucent.flow_gate import validate_contract_gate
    from lucent.task_kinds import resolve_task_kind

    script_actions: list[dict] = []
    for action in actions or []:
        if not isinstance(action, dict):
            continue
        if action.get("action_type", "task") != "task":
            continue
        kind = resolve_task_kind(
            kind=action.get("task_kind"),
            agent_type=action.get("agent_type"),
            decision_config=action.get("decision_config"),
            fusion_config=action.get("fusion_config"),
        )
        # A workflow action's payload is stored verbatim and expanded long
        # after it was saved, so a gate that cannot evaluate is refused here,
        # where the author can fix it, rather than failing a run later.
        try:
            validate_contract_gate(action.get("output_contract"), kind=kind)
        except ValueError as exc:
            title = action.get("title") or "untitled"
            raise ValueError(f"Workflow action '{title}': {exc}") from exc
        if kind == "script":
            script_actions.append(action)
    if not script_actions:
        return

    from lucent.services.entitlements import (
        CAPABILITY_SANDBOXES,
        capability_gate_message,
    )

    titles = ", ".join(
        f"'{action.get('title') or 'untitled'}'" for action in script_actions
    )
    gate_error = await capability_gate_message(
        organization_id, CAPABILITY_SANDBOXES, pool=pool
    )
    if gate_error:
        raise ValueError(
            f"Script workflow action(s) {titles} require the "
            f"'{CAPABILITY_SANDBOXES}' capability: {gate_error}"
        )

    from lucent.db.sandbox_template import (
        SandboxTemplateRepository,
        get_authorized_templates_pool,
    )
    from lucent.script_tasks import validate_script_task

    tpl_pool = await get_authorized_templates_pool(
        pool, {"id": user_id, "organization_id": organization_id}
    )
    tpl_repo = SandboxTemplateRepository(tpl_pool)

    for action in script_actions:
        title = action.get("title") or "untitled"
        if action.get("decision_config") or action.get("fusion_config"):
            raise ValueError(
                f"Script workflow action '{title}' cannot carry decision_config "
                "or fusion_config — it runs a program directly"
            )
        template_id = (
            str(
                action.get("sandbox_template_id")
                or schedule_sandbox_template_id
                or ""
            ).strip()
            or None
        )
        action_sandbox_config = action.get("sandbox_config")
        if not template_id:
            raise ValueError(
                f"Script workflow action '{title}' requires sandbox_template_id — "
                "a script runs only inside an approved sandbox template"
            )
        template = await tpl_repo.get_usable_template(template_id)
        if not template:
            raise ValueError(
                f"Script workflow action '{title}' references sandbox template "
                f"{template_id}, which was not found or is not cleared for this "
                "user"
            )
        if template.get("status") != "approved":
            raise ValueError(
                f"Script workflow action '{title}' references sandbox template "
                f"'{template.get('name')}' with status "
                f"{template.get('status')!r} — only 'approved' templates may be "
                "used by a script action"
            )
        try:
            validate_script_task(
                config=action.get("execution_config"),
                sandbox_template_id=template_id,
                sandbox_config=action_sandbox_config,
                template_config=tpl_repo.to_sandbox_config(template),
                inline_sandbox_config=(
                    action_sandbox_config is not None
                    and not action.get("sandbox_template_id")
                ),
            )
        except ValueError as exc:
            raise ValueError(
                f"Script workflow action '{title}' has an invalid "
                f"execution_config: {exc}"
            ) from exc


def _parse_cron(expression: str, after: datetime) -> datetime:
    """Calculate next run time from a cron expression (minute hour dom month dow).

    Supports: *, specific values, ranges (1-5), steps (*/15), and lists (1,3,5).
    """
    parts = expression.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {expression}")

    def _expand(field: str, min_val: int, max_val: int) -> set[int]:
        values = set()
        for item in field.split(","):
            if item == "*":
                return set(range(min_val, max_val + 1))
            if "/" in item:
                base, step = item.split("/", 1)
                step = int(step)
                start = min_val if base == "*" else int(base)
                values.update(range(start, max_val + 1, step))
            elif "-" in item:
                lo, hi = item.split("-", 1)
                values.update(range(int(lo), int(hi) + 1))
            else:
                values.add(int(item))
        return values

    minutes = _expand(parts[0], 0, 59)
    hours = _expand(parts[1], 0, 23)
    doms = _expand(parts[2], 1, 31)
    months = _expand(parts[3], 1, 12)
    # Cron DOW: 0=Sunday, 6=Saturday.  Python weekday(): 0=Monday, 6=Sunday.
    # Convert cron → Python so the comparison on line 55 is correct.
    cron_dows = _expand(parts[4], 0, 6)
    dows = {(d - 1) % 7 for d in cron_dows}

    # Standard cron: when both DOM and DOW are explicitly set (not *),
    # fire on DOM OR DOW. When either is *, AND is equivalent.
    dom_restricted = parts[2] != "*"
    dow_restricted = parts[4] != "*"
    use_or = dom_restricted and dow_restricted

    # Walk forward minute by minute from after, capped at 366 days
    candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = after + timedelta(days=366)

    while candidate < limit:
        day_match = (
            (candidate.day in doms or candidate.weekday() in dows)
            if use_or
            else (candidate.day in doms and candidate.weekday() in dows)
        )
        if (
            candidate.month in months
            and day_match
            and candidate.hour in hours
            and candidate.minute in minutes
        ):
            return candidate
        candidate += timedelta(minutes=1)

    raise ValueError(f"No next run found within 366 days for: {expression}")


# Common timezone aliases that may not be in all tzdata packages
_TZ_ALIASES = {
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
}


def _next_cron_utc(expression: str, after_utc: datetime, tz_name: str = "UTC") -> datetime:
    """Calculate next cron run in the schedule's timezone, return as UTC."""
    try:
        tz = ZoneInfo(tz_name)
    except (KeyError, Exception):
        # Fall back to IANA name if a legacy alias was used
        canonical = _TZ_ALIASES.get(tz_name, "UTC")
        tz = ZoneInfo(canonical)
    after_local = after_utc.astimezone(tz)
    next_local = _parse_cron(expression, after_local)
    return next_local.astimezone(timezone.utc).replace(tzinfo=timezone.utc)


def compute_next_run_at(
    *,
    trigger_type: str,
    schedule_type: str,
    cron_expression: str | None = None,
    interval_seconds: int | None = None,
    timezone_str: str = "UTC",
    now: datetime | None = None,
) -> datetime | None:
    """Compute a workflow's next run time.

    Single source of truth for ``next_run_at``: creation and schedule-field
    updates both derive it here so cron/interval math cannot drift between
    the two paths. Non-time-based triggers (manual/webhook/integration_event)
    have no next run.
    """
    if trigger_type != "schedule":
        return None
    now = now or datetime.now(timezone.utc)
    if schedule_type == "once":
        return now
    if schedule_type == "interval" and interval_seconds:
        return now + timedelta(seconds=interval_seconds)
    if schedule_type == "cron" and cron_expression:
        return _next_cron_utc(cron_expression, now, timezone_str)
    return None


#: Durable built-in workflow identity -> the work check that gates it.
#: Keyed by ``schedules.builtin_key`` (migration 177), never by title: titles are
#: editable and have already been renamed once, so a title is not an identity.
#: Legacy pre-backfill rows (no ``builtin_key`` yet) are mapped by their current
#: title only as a transitional fallback.
_BUILTIN_WORK_TITLE_FALLBACK: dict[str, str] = {
    "Cognitive Planning": "cognitive_planning",
    "Learning Extraction": "learning_extraction",
}

#: Inverse of the transitional fallback, used to match legacy key-less rows
#: by title when a caller only knows the durable key.
_BUILTIN_KEY_TITLE: dict[str, str] = {
    title: key for title, key in _BUILTIN_WORK_TITLE_FALLBACK.items()
}


class ScheduleRepository:
    """Manages scheduled tasks and their run history."""

    def __init__(self, pool: Pool):
        self.pool = pool

    async def has_active_request_by_title(
        self, title: str, org_id: str, *, user_id: str | None = None
    ) -> bool:
        """Whether an active request with this title exists.

        Per-user: when ``user_id`` is supplied the check is narrowed to requests
        that user owns, so one user's running workflow can never suppress
        another user's same-titled workflow. Callers on the trigger path pass
        the workflow's effective owner.
        """
        from lucent.db.requests import RequestRepository

        return await RequestRepository(self.pool).active_request_exists_by_title(
            title,
            org_id,
            user_id=user_id,
        )

    # ── System schedules ──────────────────────────────────────────────────

    async def list_daemon_service_users(self) -> list[dict]:
        """Return each organization with its optional daemon service identity."""
        async with self.pool.acquire() as conn:
            await conn.execute(runner_guc_preamble())
            try:
                rows = await conn.fetch(
                    """
                    SELECT o.id::text AS organization_id,
                           u.id::text AS daemon_user_id
                    FROM organizations o
                    LEFT JOIN users u
                      ON u.organization_id = o.id
                     AND u.external_id = 'daemon-service:' || o.id::text
                     AND u.is_active = true
                    """
                )
            finally:
                await conn.execute(tenant_guc_scrub())
        return [dict(row) for row in rows]

    async def get_system_schedule_id(self, title: str, org_id: str) -> str | None:
        """Return the ID of a system schedule if it already exists."""
        async with self.pool.acquire() as conn:
            await conn.execute(runner_guc_preamble())
            try:
                existing = await conn.fetchval(
                    """
                    SELECT 1
                    FROM schedules
                    WHERE title = $1
                      AND organization_id = $2::uuid
                      AND is_system = true
                    """,
                    title,
                    org_id,
                )
            finally:
                await conn.execute(tenant_guc_scrub())
        return str(existing) if existing else None

    async def list_organization_ids(self) -> list[str]:
        """Enumerate all organization IDs for system-level background work."""
        async with self.pool.acquire() as conn:
            await conn.execute(runner_guc_preamble())
            try:
                rows = await conn.fetch("SELECT id FROM organizations")
            finally:
                await conn.execute(tenant_guc_scrub())
        return [str(row["id"]) for row in rows]

    async def get_organization_id(self, org_id: str) -> str | None:
        """Resolve an organization ID for system-level infrastructure paths."""
        async with self.pool.acquire() as conn:
            await conn.execute(runner_guc_preamble())
            try:
                row = await conn.fetchval(
                    "SELECT id::text FROM organizations WHERE id = $1::uuid",
                    org_id,
                )
            finally:
                await conn.execute(tenant_guc_scrub())
        return row

    async def ensure_system_schedule(
        self,
        title: str,
        org_id: str,
        description: str,
        agent_type: str,
        schedule_type: str,
        interval_seconds: int | None = None,
        cron_expression: str | None = None,
        prompt: str = "",
        created_by: str | None = None,
        user_id: str | None = None,
        trigger_config: dict | None = None,
        request_template: dict | None = None,
        actions: list[dict] | None = None,
        review_instructions: str = "",
    ) -> dict:
        """Create a system-owned schedule if missing, or refresh and return it.

        Identified by title + org_id + is_system=true. Definition fields are
        refreshed from the seeding source; runtime state (enabled/status/
        next_run_at, run history) is preserved.

        ``user_id`` is the row's owner under the per-user framework (migration
        177). The owner is what makes the row runnable and attributable: a
        system row without an owner is skipped by the trigger path, so callers
        that can name the service identity as owner must pass it. ``created_by``
        remains the value the 123 owner-clearance trigger keys off.
        """
        trigger_type = _derive_trigger_type(schedule_type, "schedule")
        trigger_config = _default_trigger_config(
            trigger_type=trigger_type,
            schedule_type=schedule_type,
            cron_expression=cron_expression,
            interval_seconds=interval_seconds,
            timezone_str="UTC",
            existing=trigger_config,
        )
        request_template = _default_request_template(
            title=title,
            description=description,
            trigger_type=trigger_type,
            existing=request_template,
        )
        if not actions:
            actions = [
                _default_workflow_action(
                    title=title,
                    description=description,
                    agent_type=agent_type,
                    task_template={},
                    prompt=prompt,
                )
            ]

        async with scoped_acquire(organization_id=org_id, role="daemon") as conn:
            existing = await conn.fetchrow(
                """SELECT * FROM schedules
                   WHERE title = $1 AND organization_id = $2::uuid AND is_system = true""",
                title,
                org_id,
            )
            if existing:
                row = await conn.fetchrow(
                    """UPDATE schedules SET
                           description = $3,
                           agent_type = $4,
                           schedule_type = $5,
                           interval_seconds = $6,
                           cron_expression = $7,
                           prompt = $8,
                                                     trigger_type = $9,
                                                     trigger_config = ($10::text)::jsonb,
                                                     request_template = ($11::text)::jsonb,
                                                     actions = ($12::text)::jsonb,
                                                     review_instructions = $13,
                           user_id = COALESCE($14::uuid, user_id),
                           updated_at = NOW()
                       WHERE id = $1::uuid AND organization_id = $2::uuid
                         AND is_system = true
                       RETURNING *""",
                    str(existing["id"]),
                    org_id,
                    description,
                    agent_type,
                    schedule_type,
                    interval_seconds,
                    cron_expression,
                    prompt,
                    trigger_type,
                    json.dumps(trigger_config),
                    json.dumps(request_template),
                    json.dumps(actions),
                    review_instructions or "",
                    user_id,
                )
                return dict(row)

            now = datetime.now(timezone.utc)
            if schedule_type == "interval" and interval_seconds:
                next_run_at = now + timedelta(seconds=interval_seconds)
            elif schedule_type == "cron" and cron_expression:
                next_run_at = _next_cron_utc(cron_expression, now, "UTC")
            else:
                next_run_at = now

            row = await conn.fetchrow(
                """INSERT INTO schedules
                   (title, organization_id, description, agent_type, schedule_type,
                    interval_seconds, cron_expression, next_run_at, prompt,
                          created_by, user_id, is_system, trigger_type, trigger_config,
                          request_template, actions, review_instructions)
                         VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9,
                              $10::uuid, $11::uuid, true, $12, ($13::text)::jsonb,
                              ($14::text)::jsonb, ($15::text)::jsonb, $16)
                   RETURNING *""",
                title,
                org_id,
                description,
                agent_type,
                schedule_type,
                interval_seconds,
                cron_expression,
                next_run_at,
                prompt,
                created_by,
                user_id,
                trigger_type,
                json.dumps(trigger_config),
                json.dumps(request_template),
                json.dumps(actions),
                review_instructions or "",
            )
            return dict(row)

    # ── Schedules ─────────────────────────────────────────────────────────

    async def create_schedule(
        self,
        title: str,
        org_id: str,
        schedule_type: str = "once",
        description: str = "",
        agent_type: str = "code",
        model: str | None = None,
        reasoning_effort: str | None = None,
        task_template: dict | None = None,
        sandbox_config: dict | None = None,
        sandbox_template_id: str | None = None,
        cron_expression: str | None = None,
        interval_seconds: int | None = None,
        next_run_at: datetime | None = None,
        timezone_str: str = "UTC",
        max_runs: int | None = None,
        expires_at: datetime | None = None,
        created_by: str | None = None,
        prompt: str = "",
        trigger_type: str | None = None,
        trigger_config: dict | None = None,
        request_template: dict | None = None,
        actions: list[dict] | None = None,
        review_instructions: str = "",
        webhook_secret_hash: str | None = None,
        user_id: str | None = None,
    ) -> dict:
        # Creation-time owner default. This is the one place ``created_by`` may
        # stand in for the owner, and it is attribution — not widening. A caller
        # creating a workflow supplies an explicit ``created_by`` naming its
        # creator, and the creator owns the row they create, so deriving the
        # owner from it records who the row already belongs to rather than
        # granting access to anyone else's work. No read path (`get`, `list`,
        # `update`, `delete`, run history, due discovery) consults ``created_by``
        # for scope; they all remain fail-closed through
        # ``resolve_workflow_user_scope``. A caller that names neither ``user_id``
        # nor ``created_by`` has no identifiable owner and still fails loudly
        # below — e.g. a system-originated webhook with no creator at all must
        # not have one invented for it.
        if user_id is None and created_by is not None and str(created_by).strip():
            user_id = str(created_by)
        owner = resolve_workflow_user_scope(user_id)
        created_by = created_by or owner
        validate_sandbox_config_references(sandbox_config)
        for action in actions or []:
            if isinstance(action, dict):
                validate_sandbox_config_references(action.get("sandbox_config"))
        if schedule_type not in WORKFLOW_SCHEDULE_TYPES:
            raise ValueError(
                f"Invalid schedule_type '{schedule_type}'. Must be one of: "
                f"{', '.join(sorted(WORKFLOW_SCHEDULE_TYPES))}"
            )
        trigger = _derive_trigger_type(schedule_type, trigger_type)
        if trigger != "schedule" and schedule_type in TIME_BASED_SCHEDULE_TYPES:
            schedule_type = trigger

        # Calculate next_run_at if not provided (shared with the update path).
        if next_run_at is None:
            next_run_at = compute_next_run_at(
                trigger_type=trigger,
                schedule_type=schedule_type,
                cron_expression=cron_expression,
                interval_seconds=interval_seconds,
                timezone_str=timezone_str,
            )

        trigger_config = _default_trigger_config(
            trigger_type=trigger,
            schedule_type=schedule_type,
            cron_expression=cron_expression,
            interval_seconds=interval_seconds,
            timezone_str=timezone_str,
            max_runs=max_runs,
            expires_at=expires_at,
            existing=trigger_config,
        )
        request_template = _default_request_template(
            title=title,
            description=description,
            trigger_type=trigger,
            existing=request_template,
        )
        if not actions:
            actions = [
                _default_workflow_action(
                    title=title,
                    description=description,
                    agent_type=agent_type,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    task_template=task_template,
                    sandbox_config=sandbox_config,
                    sandbox_template_id=sandbox_template_id,
                    prompt=prompt,
                )
            ]

        async with scoped_acquire(
            user_id=owner, organization_id=org_id, role="daemon"
        ) as conn:
            row = await conn.fetchrow(
                """INSERT INTO schedules
                   (title, organization_id, description, agent_type, model, task_template,
                    reasoning_effort, sandbox_config, sandbox_template_id, schedule_type,
                    cron_expression, interval_seconds, next_run_at, timezone,
                    max_runs, expires_at, created_by, prompt, trigger_type, trigger_config,
                    request_template, actions, review_instructions, webhook_secret_hash,
                    user_id)
                   VALUES ($1, $2::uuid, $3, $4, $5, ($6::text)::jsonb, $7,
                       ($8::text)::jsonb,
                       $9::uuid, $10, $11, $12, $13, $14, $15, $16,
                       $17::uuid, $18, $19, ($20::text)::jsonb,
                       ($21::text)::jsonb, ($22::text)::jsonb,
                       $23, $24, $25::uuid)
                   RETURNING *""",
                title,
                org_id,
                description,
                agent_type,
                model,
                json.dumps(task_template or {}),
                reasoning_effort,
                json.dumps(sandbox_config) if isinstance(sandbox_config, dict)
                else sandbox_config if isinstance(sandbox_config, str) and sandbox_config
                else None,
                sandbox_template_id,
                schedule_type,
                cron_expression,
                interval_seconds,
                next_run_at,
                timezone_str,
                max_runs,
                expires_at,
                created_by,
                prompt,
                trigger,
                json.dumps(trigger_config),
                json.dumps(request_template),
                json.dumps(actions),
                review_instructions or "",
                webhook_secret_hash,
                owner,
            )
            return dict(row)

    async def get_schedule(
        self,
        schedule_id: str,
        org_id: str,
        *,
        user_id: str | None = None,
    ) -> dict | None:
        """Load one workflow owned by ``user_id`` in ``org_id``.

        Owner scoping is structural: the row must match both the organization
        and the effective user. A foreign id (another user's row, or another
        organization's) returns ``None`` — identical to a nonexistent id, so
        there is no existence leak and no creator/daemon escape hatch.
        """
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(schedule_id):
            return None
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                "SELECT * FROM schedules "
                "WHERE id = $1::uuid AND organization_id = $2::uuid "
                "AND user_id = $3::uuid",
                schedule_id,
                org_id,
                owner,
            )
            return dict(row) if row else None

    async def get_schedule_system(self, schedule_id: str, org_id: str) -> dict | None:
        """SYSTEM PLANE: load any workflow by id within one organization.

        This is the daemon scheduler's by-id fetch. The scheduler fires every
        owner's due workflows in the org, so it cannot be scoped to a single
        user by construction — but it is still org-scoped and explicitly named.
        The caller must derive the *effective owner* from the returned row's
        ``user_id`` and use that for every subsequent run/trigger operation, so
        execution acts as the workflow's owner rather than as the service
        identity. It is never reachable from a user-facing API/MCP/web request:
        those use ``get_schedule`` (owner + org predicate).
        """
        if not is_valid_uuid(schedule_id):
            return None
        async with scoped_acquire(organization_id=org_id, role="daemon") as conn:
            row = await conn.fetchrow(
                "SELECT * FROM schedules "
                "WHERE id = $1::uuid AND organization_id = $2::uuid",
                schedule_id,
                org_id,
            )
        return dict(row) if row else None

    async def get_schedule_by_id(self, schedule_id: str) -> dict | None:
        """Load an ACTIVE WEBHOOK workflow by ID without org context.

        This is only used for unauthenticated webhook ingress where the shared
        secret check happens immediately after lookup. The query itself is
        narrowed to webhook-type, enabled, active workflows so the pre-secret
        lookup can never observe (or reveal) any other schedule row — a
        paused, completed, or non-webhook row reads as "not found", and no
        other workflow state is reachable without context. Authenticated
        API/UI paths continue using get_schedule(schedule_id, org_id). The
        system branch is required because the lookup runs before any tenant
        context exists; the shared-secret check immediately after is the
        actual access control.

        This is the ONE documented pre-auth by-ID fetch in the system.
        """
        if not is_valid_uuid(schedule_id):
            return None
        async with scoped_acquire(role="system") as conn:
            row = await conn.fetchrow(
                """
                SELECT * FROM schedules
                WHERE id = $1::uuid
                  AND trigger_type = 'webhook'
                  AND enabled = true
                  AND status = 'active'
                """,
                schedule_id,
            )
        return dict(row) if row else None

    async def get_latest_run(
        self,
        *,
        org_id: str,
        schedule_run_id: str | None = None,
        request_id: str | None = None,
        user_id: str | None = None,
    ) -> dict | None:
        owner = resolve_workflow_user_scope(user_id)
        if schedule_run_id:
            if not is_valid_uuid(schedule_run_id):
                return None
            clause = (
                "WHERE sr.id = $1::uuid AND s.organization_id = $2::uuid "
                "AND s.user_id = $3::uuid"
            )
            params: tuple = (schedule_run_id, org_id, owner)
        elif request_id:
            if not is_valid_uuid(request_id):
                return None
            clause = """WHERE sr.request_id = $1::uuid
                         AND s.organization_id = $2::uuid
                         AND s.user_id = $3::uuid
                       ORDER BY sr.created_at DESC LIMIT 1"""
            params = (request_id, org_id, owner)
        else:
            return None
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                f"""SELECT sr.id::text AS schedule_run_id,
                           s.id::text AS workflow_id,
                           s.title AS workflow_title
                    FROM schedule_runs sr
                    JOIN schedules s ON s.id = sr.schedule_id
                    {clause}""",
                *params,
            )
        return dict(row) if row else None

    async def record_webhook_received(self, schedule_id: str) -> None:
        async with scoped_acquire(role="system") as conn:
            await conn.execute(
                """UPDATE schedules
                   SET webhook_last_received_at = NOW(), updated_at = NOW()
                   WHERE id = $1::uuid""",
                schedule_id,
            )

    async def list_schedules(
        self,
        org_id: str,
        status: str | None = None,
        enabled: bool | None = None,
        limit: int = 25,
        offset: int = 0,
        search: str | None = None,
        trigger_type: str | None = None,
        *,
        user_id: str | None = None,
    ) -> dict:
        """List workflows owned by ``user_id`` in ``org_id``.

        The owner predicate is unconditional; there is no creator or
        daemon-created widening path. Membership in the organization is not
        enough to see another user's workflow.
        """
        owner = resolve_workflow_user_scope(user_id)
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            conditions = [
                "organization_id = $1::uuid",
                "user_id = $2::uuid",
            ]
            params: list[Any] = [org_id, owner]
            idx = 3

            if status:
                conditions.append(f"status = ${idx}")
                params.append(status)
                idx += 1
            if enabled is not None:
                conditions.append(f"enabled = ${idx}")
                params.append(enabled)
                idx += 1
            if trigger_type:
                conditions.append(f"COALESCE(trigger_type, 'schedule') = ${idx}")
                params.append(trigger_type)
                idx += 1
            # Substring search over the fields a person remembers. LIKE
            # metacharacters are escaped so a literal "%" cannot match
            # every workflow.
            if search and search.strip():
                escaped = (
                    search.strip()
                    .replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                params.append(f"%{escaped}%")
                conditions.append(
                    f"(title ILIKE ${idx} ESCAPE '\\'"
                    f" OR description ILIKE ${idx} ESCAPE '\\')"
                )
                idx += 1

            where = " AND ".join(conditions)
            count_row = await conn.fetchrow(
                f"SELECT COUNT(*) AS total FROM schedules WHERE {where}",
                *params,
            )
            total_count = count_row["total"] if count_row else 0

            params.extend([limit, offset])
            rows = await conn.fetch(
                f"""SELECT schedules.*
                    FROM schedules
                    WHERE {where}
                    ORDER BY
                        CASE WHEN enabled AND status = 'active' THEN 0 ELSE 1 END,
                        next_run_at ASC NULLS LAST
                    LIMIT ${idx} OFFSET ${idx + 1}""",
                *params,
            )
            return {
                "items": [dict(r) for r in rows],
                "total_count": total_count,
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(rows) < total_count,
            }

    async def _check_system_schedule_protection(
        self,
        schedule_id: str,
        org_id: str,
        requester_role: str | None,
    ) -> None:
        """Raise ValueError if a daemon tries to modify a system schedule.

        System (built-in) schedules have their source of truth on disk or in the
        seeding logic.  The daemon should not modify them — changes would be
        overwritten on restart.  This is a data-layer guard: it runs before any
        owner-scope resolution so it holds even for a caller that bypassed the
        route's own role check.
        """
        if requester_role != "daemon":
            return
        if not is_valid_uuid(schedule_id):
            return
        async with scoped_acquire(organization_id=org_id, role="daemon") as conn:
            is_sys = await conn.fetchval(
                "SELECT is_system FROM schedules "
                "WHERE id = $1::uuid AND organization_id = $2::uuid",
                schedule_id, org_id,
            )
        if is_sys:
            raise ValueError(SYSTEM_SCHEDULE_PROTECTION_MSG)

    async def update_schedule(
        self,
        schedule_id: str,
        org_id: str,
        *,
        requester_role: str | None = None,
        user_id: str | None = None,
        **fields,
    ) -> dict | None:
        await self._check_system_schedule_protection(
            schedule_id, org_id, requester_role
        )
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(schedule_id):
            return None
        if not fields:
            return await self.get_schedule(schedule_id, org_id, user_id=owner)

        if "sandbox_config" in fields:
            validate_sandbox_config_references(fields["sandbox_config"])
        if "actions" in fields:
            for action in fields["actions"] or []:
                if isinstance(action, dict):
                    validate_sandbox_config_references(action.get("sandbox_config"))

        sets = []
        params: list[Any] = []
        idx = 1
        for key, val in fields.items():
            if key not in ALLOWED_SCHEDULE_COLUMNS:
                raise ValueError(f"Invalid schedule update column: {key}")
            if key in {"task_template", "sandbox_config", "trigger_config", "request_template"}:
                sets.append(f"{key} = (${idx}::text)::jsonb")
                params.append(_jsonb_param(val, default={}))
            elif key == "actions":
                sets.append(f"actions = (${idx}::text)::jsonb")
                params.append(_jsonb_param(val, default=[]))
            elif key == "sandbox_template_id":
                sets.append(f"sandbox_template_id = ${idx}::uuid")
                params.append(val)
            else:
                sets.append(f"{key} = ${idx}")
                params.append(val)
            idx += 1

        sets.append(f"updated_at = ${idx}")
        params.append(datetime.now(timezone.utc))
        idx += 1

        params.extend([schedule_id, org_id, owner])
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                f"""UPDATE schedules SET {", ".join(sets)}
                    WHERE id = ${idx}::uuid AND organization_id = ${idx + 1}::uuid
                      AND user_id = ${idx + 2}::uuid
                    RETURNING *""",
                *params,
            )
            return dict(row) if row else None

    async def toggle_schedule(
        self, schedule_id: str, org_id: str, enabled: bool,
        *, requester_role: str | None = None, user_id: str | None = None,
    ) -> dict | None:
        return await self.update_schedule(
            schedule_id, org_id,
            requester_role=requester_role, user_id=user_id, enabled=enabled,
        )

    async def delete_schedule(
        self, schedule_id: str, org_id: str, *, user_id: str | None = None
    ) -> bool:
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(schedule_id):
            return False
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            # System schedules cannot be deleted — only modified or disabled
            is_sys = await conn.fetchval(
                (
                    "SELECT is_system FROM schedules "
                    "WHERE id = $1::uuid AND organization_id = $2::uuid "
                    "AND user_id = $3::uuid"
                ),
                schedule_id,
                org_id,
                owner,
            )
            if is_sys:
                raise ValueError("System schedules cannot be deleted. Disable it instead.")
            result = await conn.execute(
                (
                    "DELETE FROM schedules "
                    "WHERE id = $1::uuid AND organization_id = $2::uuid "
                    "AND user_id = $3::uuid "
                    "AND (is_system IS NOT TRUE)"
                ),
                schedule_id,
                org_id,
                owner,
            )
            return result == "DELETE 1"

    # ── Due schedules (called by daemon) ──────────────────────────────────

    async def get_due_schedules(
        self,
        org_id: str | None = None,
        *,
        user_id: str | None = None,
    ) -> list[dict]:
        """Return this owner's due time-based workflows.

        User-plane: scoped to the caller's user by construction, so the endpoint
        that exposes it returns only the caller's own due workflows. A
        cross-user sweep (the API-side system runner) uses the explicitly named
        ``get_due_server_system_schedules`` system-plane method instead.
        """
        owner = resolve_workflow_user_scope(user_id)
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            conditions = [
                "enabled = true",
                "status = 'active'",
                "trigger_type = 'schedule'",
                "next_run_at <= now()",
                "user_id = $1::uuid",
            ]
            params: list[Any] = [owner]
            idx = 2

            if org_id:
                conditions.append(f"organization_id = ${idx}::uuid")
                params.append(org_id)
                idx += 1

            rows = await conn.fetch(
                f"""SELECT * FROM schedules
                    WHERE {" AND ".join(conditions)}
                    ORDER BY next_run_at ASC
                    LIMIT 10""",
                *params,
            )
            return [dict(r) for r in rows]

    async def get_due_schedules_for_org_system(self, org_id: str) -> list[dict]:
        """SYSTEM PLANE: every owner's due time-based workflow in one org.

        The daemon scheduler must fire each user's own workflows, and the
        user-scoped ``get_due_schedules`` cannot enumerate a whole org without
        being a user. This named system-plane method is that enumeration: it
        returns every due ``trigger_type='schedule'`` row in the org, each
        carrying its ``user_id``. It deliberately excludes
        ``execution_mode='server_side'`` rows (the API-process runner owns
        those), so the daemon never double-fires a server-side built-in.

        The daemon must then trigger each row as that row's owner (see
        ``get_schedule_system`` + ``_trigger_schedule_execution``), never as the
        org's service identity. Rows with a NULL ``user_id`` are legacy
        org-global rows awaiting the per-user backfill; they are skipped rather
        than handed to an arbitrary caller.

        Rows owned by a daemon identity are skipped as well. A daemon is never
        a human owner, and such a row cannot be triggered consistently: the
        trigger resolves one owner for the run context while the run bookkeeping
        is owner-scoped, so a daemon-owned row would resolve a human for the
        context and then fail to find its own row. Skipping is the only
        consistent treatment — it is the same predicate the seeding paths use
        (``role <> 'daemon'``), so the two can never disagree.
        """
        async with scoped_acquire(organization_id=org_id, role="daemon") as conn:
            rows = await conn.fetch(
                """SELECT s.* FROM schedules s
                   WHERE s.organization_id = $1::uuid
                     AND s.enabled = true
                     AND s.status = 'active'
                     AND s.trigger_type = 'schedule'
                     AND s.next_run_at <= now()
                     AND s.user_id IS NOT NULL
                     AND COALESCE(s.trigger_config->>'execution_mode', '')
                         <> 'server_side'
                     AND EXISTS (
                         SELECT 1 FROM users u
                         WHERE u.id = s.user_id
                           AND u.role <> 'daemon'
                           AND COALESCE(u.external_id, '')
                               NOT LIKE 'daemon-service:%'
                     )
                   ORDER BY s.next_run_at ASC
                   LIMIT 100""",
                org_id,
            )
            return [dict(r) for r in rows]

    async def get_due_server_system_schedules(self) -> list[dict]:
        """Return every due server-side system schedule across all orgs.

        This is the enumeration for the API-side system-schedule runner, which
        is a global sweep and the fallback that keeps built-in maintenance
        workflows (e.g. the stale-task reaper) firing when no daemon is present.
        ``get_due_schedules()`` caps its result at 10 — right for a single org's
        daemon/API path, but wrong for a sweep that must reach every org: in a
        multi-tenant deployment the reaper would only ever be due-enumerated for
        the orgs at the front of that capped list, so expired claims for the
        others would never be recovered. Enumerating all due server-side system
        schedules keeps each org's maintenance from being starved by unrelated
        schedules ahead of it.

        SYSTEM PLANE — the one sanctioned cross-user enumeration. It exists so
        the API-side runner can reach every owner's server-side built-in; it is
        not a user-facing read. Each returned row carries its ``user_id``, which
        the runner must pass to ``mark_schedule_run`` / ``complete_run`` so the
        trigger itself stays owner-scoped.
        """
        async with scoped_acquire(organization_id=None) as conn:
            rows = await conn.fetch(
                """SELECT * FROM schedules
                   WHERE enabled = true
                     AND status = 'active'
                     AND trigger_type = 'schedule'
                     AND next_run_at <= now()
                     AND is_system = true
                     AND trigger_config->>'execution_mode' = 'server_side'
                   ORDER BY next_run_at ASC"""
            )
            return [dict(r) for r in rows]

    # ── Built-in schedule eligibility checks ───────────────────────────────

    async def built_in_schedule_has_work(
        self,
        title: str,
        org_id: str,
        *,
        builtin_key: str | None = None,
        schedule_id: str | None = None,
        user_id: str | None = None,
    ) -> bool | None:
        """Return whether a built-in schedule has actionable work.

        The durable identity is ``schedules.builtin_key``. ``title`` is only a
        transitional fallback for legacy rows seeded before migration 177 gave
        them a key. ``None`` means the schedule is not a known model-backed
        built-in and should proceed through the normal generic trigger path.

        The result is scoped to the **owning user of the schedule row**: one
        user's qualifying memory or plan must not wake every other user's row
        sharing the same organization. The owner is taken from ``user_id`` when
        supplied, otherwise resolved from ``schedule_id``. When a schedule id
        is given but its owner cannot be resolved the answer is ``False`` —
        fail closed rather than fall back to an org-wide predicate.
        """
        key = builtin_key or _BUILTIN_WORK_TITLE_FALLBACK.get(title)
        if key not in ("learning_extraction", "cognitive_planning"):
            return None

        owner = user_id
        if owner is None and schedule_id:
            try:
                async with scoped_acquire(organization_id=org_id) as conn:
                    owner_row = await conn.fetchval(
                        "SELECT user_id FROM schedules "
                        "WHERE id = $1::uuid AND organization_id = $2::uuid",
                        schedule_id,
                        org_id,
                    )
            except Exception:  # noqa: BLE001 — unreadable state means no session
                return False
            owner = str(owner_row) if owner_row else None
            if owner is None:
                return False

        if key == "learning_extraction":
            return await self.learning_extraction_has_work(
                org_id, schedule_id=schedule_id, user_id=owner
            )
        return await self.cognitive_planning_has_work(
            org_id, schedule_id=schedule_id, user_id=owner
        )

    async def find_built_in_schedule_for_owner(
        self,
        org_id: str,
        *,
        user_id: str,
        builtin_key: str,
    ) -> dict | None:
        """Resolve one owner's seeded built-in row by its durable key.

        Model-boundary callers (the daemon dispatcher and its direct loops)
        only know a task's organization/owner/title after the request was
        materialized. They need the row's id so the work predicate can be
        evaluated with ``schedule_id`` — omitting it widens the window to a
        flat 7 days and makes the gate answer ``True`` almost always.

        ``None`` means this owner has no seeded row for the key, so the caller
        must fail closed rather than guess.
        """
        title = _BUILTIN_KEY_TITLE.get(builtin_key, builtin_key)
        async with scoped_acquire(organization_id=org_id) as conn:
            row = await conn.fetchrow(
                """
                SELECT id, title, builtin_key, agent_type, user_id
                FROM schedules
                WHERE organization_id = $1::uuid
                  AND user_id = $2::uuid
                  AND is_system = true
                  AND (
                      builtin_key = $3
                      OR (builtin_key IS NULL AND title = $4)
                  )
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                org_id,
                user_id,
                builtin_key,
                title,
            )
        return dict(row) if row else None

    async def find_built_in_schedules_for_org(
        self,
        org_id: str,
        *,
        builtin_key: str,
    ) -> list[dict]:
        """All enabled per-user seeded rows for ``builtin_key`` in one org.

        The direct cognitive/autonomic loops are org-wide (no owning user), so
        they evaluate every owner's row with its own ``schedule_id`` window.
        An empty list is a fail-closed answer: there is no row whose last run
        can scope the check.
        """
        title = _BUILTIN_KEY_TITLE.get(builtin_key, builtin_key)
        async with scoped_acquire(organization_id=org_id) as conn:
            rows = await conn.fetch(
                """
                SELECT id, title, builtin_key, agent_type, user_id
                FROM schedules
                WHERE organization_id = $1::uuid
                  AND is_system = true
                  AND enabled = true
                  AND (
                      builtin_key = $2
                      OR (builtin_key IS NULL AND title = $3)
                  )
                ORDER BY updated_at DESC
                """,
                org_id,
                builtin_key,
                title,
            )
        return [dict(row) for row in rows]

    async def learning_extraction_has_work(
        self,
        org_id: str,
        *,
        schedule_id: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        """True when recent results/feedback/rejection lessons need extraction.

        ``schedule_id`` narrows the window to the row's own last completed run.
        ``user_id`` scopes both legs to the owning user of that row: an
        org-wide predicate let one user's tagged memory satisfy every other
        user's row in the same organization.
        """
        async with scoped_acquire(organization_id=org_id) as conn:
            memory_count = await conn.fetchval(
                """
                WITH last_run AS (
                    SELECT COALESCE(
                        (
                            SELECT max(completed_at)
                            FROM schedule_runs
                            WHERE schedule_id = $2::uuid
                              AND status = 'completed'
                              AND completed_at IS NOT NULL
                        ),
                        now() - interval '7 days'
                    ) AS since
                    WHERE $2::uuid IS NOT NULL
                    UNION ALL
                    SELECT now() - interval '7 days'
                    WHERE $2::uuid IS NULL
                )
                SELECT COUNT(*)
                FROM memories, last_run
                WHERE organization_id = $1::uuid
                  AND ($3::uuid IS NULL OR user_id = $3::uuid)
                  AND deleted_at IS NULL
                  AND COALESCE(lifecycle_stage, 'active') = 'active'
                  AND updated_at >= last_run.since
                  AND (
                      COALESCE(tags, '{}'::text[])
                      && ARRAY[
                          'rejection-lesson', 'feedback-rejected',
                          'validated', 'review-outcome'
                      ]::text[]
                  )
                  AND NOT ('lesson-extracted' = ANY(COALESCE(tags, '{}'::text[])))
                  AND NOT (
                      COALESCE(tags, '{}'::text[])
                      && ARRAY['heartbeat', 'state', 'telemetry']::text[]
                  )
                """,
                org_id,
                schedule_id,
                user_id,
            )
            audit_pattern_count = await conn.fetchval(
                """
                WITH last_run AS (
                    SELECT COALESCE(
                        (
                            SELECT max(completed_at)
                            FROM schedule_runs
                            WHERE schedule_id = $2::uuid
                              AND status = 'completed'
                              AND completed_at IS NOT NULL
                        ),
                        now() - interval '7 days'
                    ) AS since
                    WHERE $2::uuid IS NOT NULL
                    UNION ALL
                    SELECT now() - interval '7 days'
                    WHERE $2::uuid IS NULL
                ), grouped AS (
                    SELECT tool_name,
                           COALESCE(failure_class, status) AS failure_class,
                           COALESCE(agent_definition_id::text, agent_type, '') AS agent_key,
                           COUNT(*) AS failure_count
                    FROM tool_call_audit_log, last_run
                    WHERE organization_id = $1::uuid
                      AND ($3::uuid IS NULL OR user_id = $3::uuid)
                      AND status IN ('failed', 'blocked')
                      AND created_at >= last_run.since
                    GROUP BY tool_name, COALESCE(failure_class, status),
                             COALESCE(agent_definition_id::text, agent_type, '')
                    HAVING COUNT(*) >= 3
                )
                SELECT COUNT(*) FROM grouped
                """,
                org_id,
                schedule_id,
                user_id,
            )
        return int(memory_count or 0) > 0 or int(audit_pattern_count or 0) > 0

    async def memory_vitality_scoring_has_work(self, org_id: str) -> bool:
        """True when a non-forgotten memory needs missing or stale vitality."""
        async with scoped_acquire(organization_id=org_id) as conn:
            count = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM memories
                WHERE organization_id = $1::uuid
                  AND deleted_at IS NULL
                  AND COALESCE(lifecycle_stage, 'active') != 'forgotten'
                  AND (
                      vitality_computed_at IS NULL
                      OR vitality_computed_at < updated_at
                      OR vitality_computed_at < now() - interval '6 hours'
                  )
                """,
                org_id,
            )
        return int(count or 0) > 0

    async def cognitive_planning_has_work(
        self,
        org_id: str,
        *,
        schedule_id: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        """True when this owner has actionable cognitive-planning work.

        A request in ``rejection_processing`` created by the owner, or any of
        the owner's plannable goal milestones, counts. ``user_id`` is the
        owning user of the schedule row; it scopes both legs so an org-wide
        signal cannot wake a row whose owner has nothing to plan. When it is
        omitted the check is org-wide (legacy callers only — every production
        path supplies the owning user).
        """
        async with scoped_acquire(organization_id=org_id) as conn:
            signal_count = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM requests
                WHERE organization_id = $1::uuid
                  AND status = 'rejection_processing'
                  AND ($2::uuid IS NULL OR created_by = $2::uuid)
                """,
                org_id,
                user_id,
            )
        if int(signal_count or 0) > 0:
            return True

        from lucent.db.requests import RequestRepository

        targets = await RequestRepository(self.pool).list_planning_targets(
            org_id,
            user_id=user_id,
            role="daemon",
            limit=1,
        )
        return bool(targets)

    async def mark_schedule_run(
        self,
        schedule_id: str,
        request_id: str | None = None,
        *,
        force: bool = False,
        advance_schedule: bool = True,
        org_id: str | None = None,
        user_id: str | None = None,
    ) -> dict | None:
        """Record a run and advance the schedule's next_run_at.

        Returns None if the schedule was already advanced (idempotency guard).
        Pass force=True to bypass the time check (e.g. manual trigger via API).

        Owner-scoped: the schedule is selected and advanced with
        ``user_id = <owner>``, so a trigger can never fire another user's
        workflow even with a correct schedule id.
        """
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(schedule_id):
            raise ValueError(f"Schedule {schedule_id} not found")
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            async with conn.transaction():
                sched = await conn.fetchrow(
                    "SELECT * FROM schedules "
                    "WHERE id = $1::uuid AND user_id = $2::uuid FOR UPDATE",
                    schedule_id,
                    owner,
                )
                if not sched:
                    raise ValueError(f"Schedule {schedule_id} not found")

                now = datetime.now(timezone.utc)

                # Idempotency guard: never fire a non-active schedule
                if sched["status"] != "active":
                    return None

                if not force:
                    # Time-based guard: if next_run_at is null (no future run
                    # scheduled) or in the future (already advanced by another
                    # cycle), skip to prevent duplicate runs.
                    if sched["next_run_at"] is None or sched["next_run_at"] > now:
                        return None
                new_run_count = (sched["run_count"] or 0) + 1

                # Create the run record
                run = await conn.fetchrow(
                    """INSERT INTO schedule_runs (schedule_id, request_id, status, started_at)
                       VALUES ($1::uuid, $2::uuid, 'running', $3)
                       RETURNING *""",
                    schedule_id,
                    request_id,
                    now,
                )

                # Calculate next run. Webhook/manual workflows can record a
                # run without advancing time-based scheduling state.
                next_run = sched["next_run_at"] if not advance_schedule else None
                new_status = sched["status"]

                if advance_schedule:
                    if sched["schedule_type"] == "once":
                        new_status = "completed"
                    elif sched["schedule_type"] == "interval":
                        next_run = now + timedelta(seconds=sched["interval_seconds"])
                    elif sched["schedule_type"] == "cron" and sched["cron_expression"]:
                        try:
                            tz_name = sched.get("timezone") or "UTC"
                            next_run = _next_cron_utc(sched["cron_expression"], now, tz_name)
                        except ValueError:
                            new_status = "expired"

                    # Check if we've hit max_runs
                    if sched["max_runs"] and new_run_count >= sched["max_runs"]:
                        new_status = "completed"
                        next_run = None

                    # Check expiration
                    if sched["expires_at"] and next_run and next_run > sched["expires_at"]:
                        new_status = "expired"
                        next_run = None

                await conn.execute(
                    """UPDATE schedules SET
                       last_run_at = $2, run_count = $3,
                       next_run_at = $4, status = $5, updated_at = $2
                       WHERE id = $1::uuid AND user_id = $6::uuid""",
                    schedule_id,
                    now,
                    new_run_count,
                    next_run,
                    new_status,
                    owner,
                )

                return dict(run)

    async def complete_run(
        self,
        run_id: str,
        result: str | None = None,
        org_id: str | None = None,
        *,
        user_id: str | None = None,
    ) -> dict | None:
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(run_id):
            return None
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                """UPDATE schedule_runs sr SET
                   status = 'completed', completed_at = now(), result = $2
                   FROM schedules s
                   WHERE sr.id = $1::uuid
                     AND s.id = sr.schedule_id
                     AND s.user_id = $3::uuid
                   RETURNING sr.*""",
                run_id,
                result,
                owner,
            )
            return dict(row) if row else None

    async def fail_run(
        self,
        run_id: str,
        error: str | None = None,
        org_id: str | None = None,
        *,
        user_id: str | None = None,
    ) -> dict | None:
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(run_id):
            return None
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                """UPDATE schedule_runs sr SET
                   status = 'failed', completed_at = now(), error = $2
                   FROM schedules s
                   WHERE sr.id = $1::uuid
                     AND s.id = sr.schedule_id
                     AND s.user_id = $3::uuid
                   RETURNING sr.*""",
                run_id,
                error,
                owner,
            )
            return dict(row) if row else None

    async def link_run_to_request(
        self,
        run_id: str,
        request_id: str,
        org_id: str | None = None,
        *,
        user_id: str | None = None,
    ) -> None:
        """Set the request_id on a schedule run after the request is created."""
        owner = resolve_workflow_user_scope(user_id)
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            await conn.execute(
                """UPDATE schedule_runs sr SET request_id = $2::uuid
                   FROM schedules s
                   WHERE sr.id = $1::uuid
                     AND s.id = sr.schedule_id
                     AND s.user_id = $3::uuid""",
                run_id,
                request_id,
                owner,
            )

    # ── Run history ───────────────────────────────────────────────────────

    async def list_runs(
        self,
        schedule_id: str,
        limit: int = 25,
        offset: int = 0,
        org_id: str | None = None,
        *,
        user_id: str | None = None,
    ) -> dict:
        owner = resolve_workflow_user_scope(user_id)
        if not is_valid_uuid(schedule_id):
            return {
                "items": [],
                "total_count": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
            }
        conditions = ["sr.schedule_id = $1::uuid", "s.user_id = $2::uuid"]
        params: list[Any] = [schedule_id, owner]
        if org_id:
            conditions.append(f"s.organization_id = ${len(params) + 1}::uuid")
            params.append(org_id)
        join = "FROM schedule_runs sr JOIN schedules s ON s.id = sr.schedule_id"
        where = " AND ".join(conditions)
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            count_row = await conn.fetchrow(
                f"SELECT COUNT(*) AS total {join} WHERE {where}",
                *params,
            )
            total_count = count_row["total"] if count_row else 0
            rows = await conn.fetch(
                f"""SELECT sr.* {join} WHERE {where}
                    ORDER BY sr.created_at DESC
                    LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}""",
                *params,
                limit,
                offset,
            )
            return {
                "items": [dict(r) for r in rows],
                "total_count": total_count,
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(rows) < total_count,
            }

    async def get_schedule_with_runs(
        self,
        schedule_id: str,
        org_id: str,
        *,
        user_id: str | None = None,
    ) -> dict | None:
        """Load a workflow owned by ``user_id`` with its recent run history."""
        owner = resolve_workflow_user_scope(user_id)
        sched = await self.get_schedule(
            schedule_id,
            org_id,
            user_id=owner,
        )
        if not sched:
            return None
        # Pass org_id explicitly: list_runs() fails closed via scoped_acquire,
        # and MCP tool calls carry no ambient tenant scope to fall back on.
        sched["runs"] = (
            await self.list_runs(schedule_id, org_id=org_id, user_id=owner)
        )["items"]
        return sched

    # ── Summary ───────────────────────────────────────────────────────────

    async def get_summary(
        self,
        org_id: str,
        *,
        user_id: str | None = None,
    ) -> dict:
        """Counts over the caller's own workflows only (owner + org)."""
        owner = resolve_workflow_user_scope(user_id)
        async with scoped_acquire(user_id=owner, organization_id=org_id) as conn:
            params: list[Any] = [org_id, owner]
            row = await conn.fetchrow(
                """SELECT
                   count(*) as total,
                   count(*) FILTER (WHERE enabled AND status = 'active') as active,
                   count(*) FILTER (WHERE NOT enabled OR status = 'paused') as paused,
                   count(*) FILTER (WHERE status = 'completed') as completed,
                   count(*) FILTER (
                       WHERE next_run_at <= now() AND enabled
                       AND status = 'active'
                   ) as due_now,
                   count(*) FILTER (WHERE schedule_type = 'once') as one_time,
                   count(*) FILTER (WHERE schedule_type = 'interval') as interval,
                   count(*) FILTER (WHERE schedule_type = 'cron') as cron,
                   count(*) FILTER (WHERE trigger_type = 'schedule') as scheduled,
                   count(*) FILTER (WHERE trigger_type = 'webhook') as webhook,
                   count(*) FILTER (WHERE trigger_type = 'manual') as manual,
                   count(*) FILTER (WHERE trigger_type = 'integration_event') as integration_event
                         FROM schedules
                         WHERE organization_id = $1::uuid
                           AND user_id = $2::uuid""",
                     *params,
            )
            return dict(row)

    # ── Clearance-driven usage reads ──────────────────────────────────────

    async def _authorized_fetchrow(self, query: str, *params: object):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(query, *params)

    async def _authorized_fetch(self, query: str, *params: object):
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *params)

    async def list_schedules_accessible_by(
        self,
        user_id: str,
        org_id: str,
        *,
        trigger_type: str | None = None,
        status: str | None = None,
        enabled: bool | None = None,
        limit: int = 25,
        offset: int = 0,
        search: str | None = None,
    ) -> dict:
        """List schedules cleared for *use* by the pool's principal.

        Clearance-driven and default-deny on an authorized pool; a role
        grants nothing. The org predicate stays in the caller's SQL
        (defense in depth); status/enabled filters stay the caller's
        lifecycle filters.
        """
        if not isinstance(self.pool, AuthorizedDatabasePool):
            raise TypeError(
                "Schedule usage reads require an AuthorizedDatabasePool "
                "built for the schedules policy (usage is clearance-driven "
                "and default-deny)"
            )
        params: list[Any] = [org_id]
        conditions = ["sc.organization_id = $1::uuid"]
        if trigger_type is not None:
            conditions.append(f"sc.trigger_type = ${len(params) + 1}")
            params.append(trigger_type)
        if status is not None:
            conditions.append(f"sc.status = ${len(params) + 1}")
            params.append(status)
        if enabled is not None:
            conditions.append(f"sc.enabled = ${len(params) + 1}")
            params.append(enabled)
        # Same escaped substring match as list_schedules.
        if search and search.strip():
            escaped = (
                search.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            params.append(f"%{escaped}%")
            conditions.append(
                f"(sc.title ILIKE ${len(params)} ESCAPE '\\'"
                f" OR sc.description ILIKE ${len(params)} ESCAPE '\\')"
            )

        where = " AND ".join(conditions)
        count_query = f"SELECT COUNT(*) AS total FROM schedules sc WHERE {where}"
        query = (
            f"SELECT sc.* FROM schedules sc WHERE {where} "
            "ORDER BY "
            "CASE WHEN sc.enabled AND sc.status = 'active' THEN 0 ELSE 1 END, "
            f"sc.next_run_at ASC NULLS LAST LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
        )
        params_with_page = [*params, limit, offset]

        count_row = await self._authorized_fetchrow(count_query, *params)
        total_count = count_row["total"] if count_row else 0
        rows = await self._authorized_fetch(query, *params_with_page)
        return {
            "items": [dict(r) for r in rows],
            "total_count": total_count,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(rows) < total_count,
        }

    async def get_summary_accessible_by(self, org_id: str) -> dict:
        """Summary counts over the schedules cleared for *use* by the pool's
        principal (same shape as `get_summary`; a role grants nothing)."""
        if not isinstance(self.pool, AuthorizedDatabasePool):
            raise TypeError(
                "Schedule usage reads require an AuthorizedDatabasePool "
                "built for the schedules policy (usage is clearance-driven "
                "and default-deny)"
            )
        row = await self._authorized_fetchrow(
            """SELECT
               count(*) AS total,
               count(*) FILTER (WHERE sc.enabled AND sc.status = 'active') AS active,
               count(*) FILTER (WHERE NOT sc.enabled OR sc.status = 'paused') AS paused,
               count(*) FILTER (WHERE sc.status = 'completed') AS completed,
               count(*) FILTER (WHERE sc.next_run_at <= now() AND sc.enabled
                   AND sc.status = 'active') AS due_now,
               count(*) FILTER (WHERE sc.schedule_type = 'once') AS one_time,
               count(*) FILTER (WHERE sc.schedule_type = 'interval') AS interval,
               count(*) FILTER (WHERE sc.schedule_type = 'cron') AS cron,
               count(*) FILTER (WHERE sc.trigger_type = 'schedule') AS scheduled,
               count(*) FILTER (WHERE sc.trigger_type = 'webhook') AS webhook,
               count(*) FILTER (WHERE sc.trigger_type = 'manual') AS manual,
               count(*) FILTER (WHERE sc.trigger_type = 'integration_event')
                   AS integration_event
               FROM schedules sc WHERE sc.organization_id = $1::uuid""",
            org_id,
        )
        return dict(row) if row else {}

    async def get_usable_schedule(
        self, schedule_id: str, org_id: str | None = None
    ) -> dict | None:
        """By-ID *usage* probe: the schedule must be cleared for this principal.

        ``org_id`` is an explicit tenant boundary in the caller's SQL (defense in
        depth over the clearance rewrite): a caller that names a workflow id from
        another organization receives the same ``None`` as a nonexistent id.
        """
        if not isinstance(self.pool, AuthorizedDatabasePool):
            raise TypeError("Schedule usage reads require an AuthorizedDatabasePool")
        if not is_valid_uuid(schedule_id):
            return None
        if org_id:
            row = await self._authorized_fetchrow(
                "SELECT sc.* FROM schedules sc "
                "WHERE sc.id = $1::uuid AND sc.organization_id = $2::uuid",
                schedule_id,
                org_id,
            )
        else:
            row = await self._authorized_fetchrow(
                "SELECT sc.* FROM schedules sc WHERE sc.id = $1::uuid",
                schedule_id,
            )
        return dict(row) if row else None
