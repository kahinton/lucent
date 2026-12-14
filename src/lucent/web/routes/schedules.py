"""Workflow and legacy schedule management routes."""

import json
from math import ceil
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from lucent.auth_providers import CSRF_COOKIE_NAME
from lucent.db import get_pool
from lucent.rbac import Role
from lucent.script_tasks import summarize_tool_access
from lucent.settings import auto_selection_enabled
from lucent.workflow_actions import normalize_workflow_action

from ._shared import _check_csrf, _parse_env_vars, get_user_context, templates

router = APIRouter()

ALLOWED_PER_PAGE = {10, 25, 50, 100}


def _is_management_role(user) -> bool:
    role = user.role if isinstance(user.role, Role) else Role(str(user.role))
    return role >= Role.ADMIN


def _role_value(user) -> str:
    role = user.role if isinstance(user.role, Role) else Role(str(user.role))
    return role.value


async def _get_schedule_for_web(pool, user, schedule_id: str, *, write: bool = False):
    """Fetch a schedule for the caller, owner-scoped by construction.

    Every human principal — admin/owner included — is limited to rows owned by
    the caller in the caller's organization; a foreign id returns ``None`` and
    the route answers 404 exactly as for a nonexistent id. Members probe their
    clearances (default-deny) through the authorized pool. ``write=True``
    demands a write-level clearance for mutating routes (read-only grantees can
    view, not act).
    """
    from lucent.db.schedules import (
        ScheduleRepository,
        get_authorized_schedules_pool,
    )

    repo = ScheduleRepository(pool)
    org_id = str(user.organization_id)
    if _is_management_role(user):
        # Owner-scoped by construction: an admin/owner opening another user's
        # workflow id gets None — the same 404 as a nonexistent id. There is no
        # implicit org-wide management read on this path.
        return await repo.get_schedule(
            schedule_id, org_id, user_id=str(user.id)
        )
    authorized = await get_authorized_schedules_pool(
        pool,
        {"id": str(user.id), "organization_id": org_id},
        required_clearance="write" if write else "read",
    )
    return await ScheduleRepository(authorized).get_usable_schedule(
        schedule_id, org_id
    )


def _annotate_workflow_execution(sched: dict[str, Any]) -> None:
    """Add template-friendly execution flags derived from workflow actions."""
    actions = sched.get("actions") or []
    if not isinstance(actions, list):
        actions = []
    # Legacy rows were written before the per-kind shape existed. Normalize on
    # read (never strict) so they render with only their own fields and no
    # migration is needed; a row that cannot even be kind-resolved stays as
    # stored rather than breaking the page.
    normalized: list[dict[str, Any]] = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict):
            continue
        try:
            normalized.append(normalize_workflow_action(action, index=index))
        except ValueError:
            normalized.append(action)
    actions = normalized
    sched["actions"] = actions
    server_actions = [
        action
        for action in actions
        if isinstance(action, dict) and action.get("action_type") == "server_function"
    ]
    interaction_actions = [
        action
        for action in actions
        if isinstance(action, dict) and action.get("action_type") == "user_interaction"
    ]
    task_actions = [
        action
        for action in actions
        if isinstance(action, dict) and action.get("action_type", "task") == "task"
    ]
    sched["server_actions"] = server_actions
    sched["interaction_actions"] = interaction_actions
    sched["is_server_workflow"] = bool(server_actions)

    # What a script action may reach when it runs. A schedule has not run yet,
    # so there is no minted key to report; the declaration (tools and
    # allow_writes) is shown before the first run.
    for action in actions:
        if isinstance(action, dict) and action.get("task_kind") == "script":
            config = action.get("execution_config")
            declaration = (
                config.get("tool_access") if isinstance(config, dict) else None
            )
            action["tool_access_summary"] = summarize_tool_access(declaration)
    if server_actions:
        action = server_actions[0]
        sched["executor_label"] = "Server function"
        sched["executor_detail"] = action.get("function") or "api_process"
    elif interaction_actions and not task_actions:
        sched["executor_label"] = "Handoff"
        sched["executor_detail"] = f"{len(interaction_actions)} handoff action(s)"
    else:
        sched["executor_label"] = "Agent"
        sched["executor_detail"] = sched.get("agent_type") or "default"


# =============================================================================
# Workflows / Schedules
# =============================================================================


@router.get("/workflows", response_class=HTMLResponse)
@router.get("/schedules", response_class=HTMLResponse)
async def schedules_list(
    request: Request,
    status: str | None = None,
    enabled: str | None = None,
    trigger: str | None = None,
    q: str | None = None,
    page: int = 1,
    per_page: int = 25,
):
    """List all workflows with filtering. /schedules remains a compatibility alias."""
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.schedules import (
        ScheduleRepository,
        get_authorized_schedules_pool,
    )

    repo = ScheduleRepository(pool)

    page = max(1, page)
    per_page = per_page if per_page in ALLOWED_PER_PAGE else 25
    offset = (page - 1) * per_page

    org_id = str(user.organization_id)
    search_query = (q or "").strip() or None
    trigger_filter = (trigger or "").strip() or None
    enabled_filter = True if enabled == "true" else (False if enabled == "false" else None)
    # "Paused" is not a status in this schema — a paused workflow keeps its
    # status ('active') and is merely disabled. Filtering `status='paused'`
    # therefore matched nothing, which is why the old Paused pill looked broken
    # even though the summary counted several. Map the UI concept onto the real
    # column for the query, but keep the ORIGINAL value for the template so the
    # dropdown stays selected and the Clear link keeps appearing.
    status_filter = status
    if status_filter == "paused":
        status_filter = None
        enabled_filter = False
    if _is_management_role(user):
        result = await repo.list_schedules(
            org_id,
            status=status_filter,
            enabled=enabled_filter,
            user_id=str(user.id),
            limit=per_page,
            offset=offset,
            search=search_query,
            trigger_type=trigger_filter,
        )
    else:
        authorized = await get_authorized_schedules_pool(
            pool, {"id": str(user.id), "organization_id": org_id}
        )
        result = await ScheduleRepository(authorized).list_schedules_accessible_by(
            str(user.id),
            org_id,
            status=status_filter,
            enabled=enabled_filter,
            limit=per_page,
            offset=offset,
            search=search_query,
            trigger_type=trigger_filter,
        )
    schedules = result["items"]
    for sched in schedules:
        json_fields = (("actions", []), ("trigger_config", {}), ("request_template", {}))
        for json_col, default in json_fields:
            if isinstance(sched.get(json_col), str):
                try:
                    sched[json_col] = json.loads(sched[json_col])
                except (TypeError, ValueError):
                    sched[json_col] = default
        _annotate_workflow_execution(sched)
    total_count = result["total_count"]
    total_pages = ceil(total_count / per_page) if total_count > 0 else 1
    page = min(page, total_pages)
    if _is_management_role(user):
        summary = await repo.get_summary(org_id, user_id=str(user.id))
    else:
        authorized = await get_authorized_schedules_pool(
            pool, {"id": str(user.id), "organization_id": org_id}
        )
        summary = await ScheduleRepository(authorized).get_summary_accessible_by(org_id)
    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"

    return templates.TemplateResponse(
        request,
        "schedules_list.html",
        {
            "user": user,
            "schedules": schedules,
            "summary": summary,
            "filter_status": status,
            "filter_enabled": enabled,
            "filter_trigger": trigger_filter,
            "search_query": search_query,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "total_count": total_count,
            "base_path": base_path,
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
        },
    )


async def _workflow_form_options(pool, user) -> dict[str, Any]:
    from lucent.db.definitions import DefinitionRepository
    from lucent.db.models import ModelRepository, get_authorized_models_pool
    from lucent.db.sandbox_template import (
        SandboxTemplateRepository,
        get_authorized_templates_pool,
    )

    role_value = user.role if isinstance(user.role, str) else user.role.value
    def_repo = DefinitionRepository(pool)
    active_agents = (
        await def_repo.list_agents(
            str(user.organization_id),
            status="active",
            requester_user_id=str(user.id),
            requester_role=role_value,
            limit=500,
        )
    )["items"]
    workflow_composer_agent = next(
        (agent for agent in active_agents if agent.get("name") == "workflow-composer"),
        None,
    )
    model_pool = await get_authorized_models_pool(
        pool,
        {"id": str(user.id), "organization_id": str(user.organization_id)},
    )
    model_rows = (
        await ModelRepository(model_pool).list_models_accessible_by(
            str(user.id),
            str(user.organization_id),
        )
    )["items"]
    available_models = [
        {
            "id": model["id"],
            "name": model["name"] or model["id"],
            "reasoning_efforts": list(model.get("reasoning_efforts") or []),
            "model_class": model.get("model_class") or "language",
        }
        for model in model_rows
    ]
    available_models.sort(key=lambda m: m["id"])
    if auto_selection_enabled(organization_id=str(user.organization_id)):
        # The pseudo-id resolves at dispatch through the auto-selection
        # arbiter (flag-gated); decision-check cards exclude it client-side.
        available_models.insert(
            0,
            {
                "id": "auto",
                "name": "Auto — chosen at dispatch",
                "reasoning_efforts": [],
                "model_class": "language",
            },
        )
    sandbox_pool = await get_authorized_templates_pool(
        pool, {"id": str(user.id), "organization_id": str(user.organization_id)}
    )
    sandbox_rows = (
        await SandboxTemplateRepository(sandbox_pool).list_templates_accessible_by(
            str(user.id),
            str(user.organization_id),
            status="approved",
        )
    )["items"]
    available_sandbox_templates = [
        {"id": str(template["id"]), "name": template["name"]}
        for template in sandbox_rows
    ]
    return {
        "active_agents": active_agents,
        "available_models": available_models,
        "available_sandbox_templates": available_sandbox_templates,
        "workflow_composer_agent": workflow_composer_agent,
    }


@router.get("/workflows/new", response_class=HTMLResponse)
async def workflow_new(request: Request):
    """Guided workflow creation wizard."""
    user = await get_user_context(request)
    pool = await get_pool()
    options = await _workflow_form_options(pool, user)
    return templates.TemplateResponse(
        request,
        "workflow_new.html",
        {
            "user": user,
            "base_path": "/workflows",
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
            **options,
        },
    )


def _form_list(form, key: str) -> list[str]:
    return [str(v or "") for v in form.getlist(key)]


def _form_value(values: list[str], index: int, default: str = "") -> str:
    if index >= len(values):
        return default
    return values[index].strip()


async def _validate_action_template(
    repo, template_id: str | None, *, org_id: str | None = None
) -> str | None:
    """Per-action sandbox template validation (clearance probe, approved only).

    ``repo`` must be a SandboxTemplateRepository built on an authorized
    templates pool — the probe is clearance-driven and default-deny. When
    ``org_id`` is supplied, the custom_sandboxes entitlement is checked too so
    an organization without the capability is refused here rather than at
    dispatch only (the binding gate is
    ``daemon/sandbox/lifecycle._create_task_sandbox``).
    """
    if not template_id:
        return None
    if org_id:
        from lucent.services.entitlements import (
            CAPABILITY_SANDBOXES,
            capability_gate_message,
        )

        gate_error = await capability_gate_message(org_id, CAPABILITY_SANDBOXES)
        if gate_error:
            raise HTTPException(409, gate_error)
    template = await repo.get_usable_template(template_id)
    if not template:
        raise HTTPException(
            404,
            f"Sandbox template {template_id} not found or not cleared for this user",
        )
    if template.get("status") != "approved":
        raise HTTPException(
            409,
            f"Sandbox template '{template.get('name')}' has status "
            f"{template.get('status')!r} — only 'approved' templates may be "
            "scheduled. A human admin must approve it first.",
        )
    return template_id


def _parse_step_decision_config(
    raw_json: str, *, step_number: int, agent_type: str
) -> dict | None:
    """Parse + validate the wizard's per-step decision-questions JSON.

    Required whenever the step's agent is ``decision-step``; rejected for
    any other agent type (the payload only pairs with decision steps).
    """
    from lucent.db.requests import validate_decision_config
    from lucent.model_registry import validate_decision_model

    if not raw_json:
        if agent_type == "decision-step":
            raise HTTPException(
                422,
                f"Step {step_number} uses the decision-step agent — add at "
                "least one question in the Decision editor",
            )
        return None
    if agent_type != "decision-step":
        raise HTTPException(
            422,
            f"Step {step_number} has decision questions JSON but its agent "
            f"is '{agent_type}' — decision questions require the "
            "decision-step agent",
        )
    try:
        config = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            422,
            f"Invalid decision questions JSON for step {step_number}: {exc.msg}",
        ) from exc
    try:
        validate_decision_config(config)
    except ValueError as exc:
        raise HTTPException(
            422, f"Step {step_number} decision questions: {exc}"
        ) from exc
    if config.get("model"):
        model_error = validate_decision_model(config["model"])
        if model_error:
            raise HTTPException(422, f"Step {step_number} decision model: {model_error}")
    return config


def _decision_line_items(text: str) -> list[str]:
    """Non-empty stripped lines (score legend levels)."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _row_slice(slices: list[list[dict]], idx: int) -> list[dict]:
    return slices[idx] if idx < len(slices) else []


def _slice_decision_questions(form, counts: list[str]) -> list[list[dict]]:
    """Slice the global per-question getlists into per-step row groups.

    The step cards carry one hidden ``action_decision_q_count`` each; the
    global ``decision_q_*`` lists are consumed sequentially so steps can be
    added/reordered as whole cards without reindexing fields.
    """
    names = _form_list(form, "decision_q_name")
    qtypes = _form_list(form, "decision_q_type")
    instructions = _form_list(form, "decision_q_instructions")
    criteria = _form_list(form, "decision_q_criteria")
    mins = _form_list(form, "decision_q_min")
    cursor = 0
    slices: list[list[dict]] = []
    for raw_count in counts:
        try:
            count = max(0, int(raw_count))
        except ValueError:
            count = 0
        rows: list[dict] = []
        for position in range(count):
            index = cursor + position
            rows.append(
                {
                    "name": _form_value(names, index),
                    "type": _form_value(qtypes, index, "noul"),
                    "instructions": _form_value(instructions, index),
                    "criteria": _form_value(criteria, index),
                    "min": _form_value(mins, index),
                }
            )
        cursor += count
        slices.append(rows)
    return slices


def _row_has_decision_content(*, raw_json: str, rows: list[dict]) -> bool:
    if raw_json.strip():
        return True
    return any(
        row["name"] or row["instructions"] or row["criteria"] or row["min"]
        for row in rows
    )


def _build_decision_config_from_rows(
    rows: list[dict], *, on_fail: str, state_text: str, step_number: int
) -> dict:
    """Assemble a decision_config from the wizard's question-editor rows."""
    from lucent.db.requests import validate_decision_config

    questions: list[dict[str, Any]] = []
    thresholds: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row["name"].strip()
        qtype = row["type"] or "noul"
        if qtype == "choice" and row["min"].strip():
            raise HTTPException(
                422,
                f"Step {step_number}: '{name or 'question'}' is a choice "
                "question — choice answers are classifications and cannot "
                "carry a threshold. Leave the minimum blank.",
            )
        question: dict[str, Any] = {
            "name": name,
            "type": qtype,
            "instructions": row["instructions"].strip(),
        }
        if qtype == "score":
            levels = _decision_line_items(row["criteria"])
            if levels:
                question["criteria"] = levels
        elif qtype == "choice":
            options = _parse_env_vars(row["criteria"])
            if options:
                question["criteria"] = options
        questions.append(question)
        if qtype != "choice" and row["min"].strip():
            try:
                minimum = float(row["min"].strip())
            except ValueError:
                raise HTTPException(
                    422,
                    f"Step {step_number}: the minimum for '{name or 'question'}' "
                    "must be a number — for a noul question 0–1 (e.g. 0.6), "
                    "for a score question a level index (0 = lowest)",
                ) from None
            thresholds[name] = {"min": minimum}

    on_fail_value = on_fail.strip()
    if on_fail_value and on_fail_value not in (
        "fail_task",
        "needs_review",
        "stop_flow",
    ):
        raise HTTPException(
            422,
            f"Step {step_number}: invalid decision failure action — use "
            "'Fail the step', 'Route the step for review', or 'Stop the flow'",
        )
    if thresholds:
        threshold_policy: dict[str, Any] = {
            "questions": thresholds,
            "on_fail": on_fail_value or "fail_task",
        }
    elif on_fail_value:
        raise HTTPException(
            422,
            f"Step {step_number}: you chose a failure action but set no "
            "question minimum — set a minimum for at least one question, "
            "or leave the failure action on 'Record answers only'",
        )
    else:
        threshold_policy = None

    config: dict[str, Any] = {"questions": questions}
    state = _parse_env_vars(state_text)
    if state:
        config["state"] = state
    if threshold_policy:
        config["threshold_policy"] = threshold_policy
    try:
        validate_decision_config(config)
    except ValueError as exc:
        raise HTTPException(
            422, f"Step {step_number} decision questions: {exc}"
        ) from exc
    return config


def _parse_step_decision(
    *,
    raw_json: str,
    rows: list[dict],
    on_fail: str,
    state_text: str,
    step_number: int,
    agent_type: str,
    existing_config: dict | None = None,
) -> dict | None:
    """Resolve one wizard step's decision_config.

    Precedence: non-empty raw JSON wins, then non-blank builder question
    rows, then (edit only) the step's existing config kept untouched.
    """
    if agent_type != "decision-step":
        if _row_has_decision_content(raw_json=raw_json, rows=rows):
            raise HTTPException(
                422,
                f"Step {step_number} has decision questions but its agent "
                f"is '{agent_type}' — decision questions require the "
                "decision-step agent",
            )
        return None
    if raw_json.strip():
        return _parse_step_decision_config(
            raw_json, step_number=step_number, agent_type=agent_type,
        )
    real_rows = [
        row
        for row in rows
        if row["name"] or row["instructions"] or row["criteria"] or row["min"]
    ]
    if real_rows:
        return _build_decision_config_from_rows(
            real_rows,
            on_fail=on_fail,
            state_text=state_text,
            step_number=step_number,
        )
    if existing_config is not None:
        return existing_config
    raise HTTPException(
        422,
        f"Step {step_number} uses the decision-step agent — add at least "
        "one question in the Decision editor",
    )


# ── Visual step editor → stored action ────────────────────────────────────
#
# The builder posts one ``action_payload_json`` per step card, built from the
# fields the selected kind actually owns. These helpers turn that payload into
# the stored action shape; a hidden field is never part of it.

STEP_KINDS: tuple[str, ...] = ("agent", "script", "decision", "fusion", "user_interaction")

INTERACTION_TYPES = frozenset(
    {"message", "clarification", "review", "decision", "workflow_output", "handoff"}
)


def _step_payloads(form) -> list[dict[str, Any] | None]:
    """Per-row payloads posted by workflow_decision_ui.js, in row order."""
    payloads: list[dict[str, Any] | None] = []
    for raw in _form_list(form, "action_payload_json"):
        raw = raw.strip()
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        payloads.append(parsed if isinstance(parsed, dict) else None)
    return payloads


def _step_existing_actions(form) -> list[dict[str, Any]]:
    """The stored action each edit row was hydrated from, in row order."""
    rows: list[dict[str, Any]] = []
    for raw in _form_list(form, "action_existing_json"):
        parsed: Any = None
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        rows.append(parsed if isinstance(parsed, dict) else {})
    return rows


async def _step_sandbox_config(
    payload: dict[str, Any],
    *,
    existing: dict[str, Any],
    step_number: int,
    org_id: str,
    prune_missing: bool,
) -> dict[str, Any]:
    """Merge the runtime controls over the step's sandbox_config JSON."""
    sandbox_json = str(payload.get("sandbox_config_json") or "").strip()
    if sandbox_json:
        try:
            sandbox_config = json.loads(sandbox_json)
        except json.JSONDecodeError as exc:
            raise HTTPException(422, f"Invalid sandbox JSON for step {step_number}") from exc
        if not isinstance(sandbox_config, dict):
            raise HTTPException(422, f"Sandbox config for step {step_number} must be an object")
        # Same entitlement the dispatch gate enforces, without a template.
        from lucent.services.entitlements import (
            CAPABILITY_SANDBOXES,
            capability_gate_message,
        )

        gate_error = await capability_gate_message(org_id, CAPABILITY_SANDBOXES)
        if gate_error:
            raise HTTPException(409, gate_error)
    else:
        sandbox_config = dict(existing.get("sandbox_config") or {})
    if not isinstance(sandbox_config, dict):
        sandbox_config = {}

    for key, value in (
        ("repo_url", str(payload.get("repo_url") or "").strip()),
        ("branch", str(payload.get("branch") or "").strip()),
        ("output_mode", str(payload.get("output_mode") or "").strip()),
    ):
        if value:
            sandbox_config[key] = value
        elif prune_missing:
            sandbox_config.pop(key, None)
    timeout = str(payload.get("timeout_seconds") or "").strip()
    if timeout:
        try:
            sandbox_config["timeout_seconds"] = max(60, int(timeout))
        except ValueError as exc:
            raise HTTPException(
                422, f"Step {step_number} timeout must be a number"
            ) from exc
    elif prune_missing:
        sandbox_config.pop("timeout_seconds", None)
    for key, field_name in (
        ("commit_approved", "commit_approved"),
        ("reuse_within_request", "reuse_sandbox"),
    ):
        if payload.get(field_name) is True:
            sandbox_config[key] = True
        else:
            sandbox_config.pop(key, None)
    return sandbox_config


def _step_output_contract(
    payload: dict[str, Any], *, step_number: int
) -> dict[str, Any] | None:
    """The step's output_contract, or None when the schema is blank."""
    schema_json = str(payload.get("output_schema_json") or "").strip()
    if not schema_json:
        return None
    try:
        output_schema = json.loads(schema_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(422, f"Invalid output schema for step {step_number}") from exc
    if not isinstance(output_schema, dict):
        raise HTTPException(422, f"Output schema for step {step_number} must be an object")
    try:
        max_retries = max(0, int(str(payload.get("output_retries") or "1")))
    except ValueError as exc:
        raise HTTPException(
            422, f"Step {step_number} output retries must be a number"
        ) from exc
    on_failure = str(payload.get("output_failure") or "fallback")
    if on_failure not in {"fail", "fallback", "retry_then_fallback"}:
        raise HTTPException(422, f"Invalid output failure policy for step {step_number}")
    return {
        "json_schema": output_schema,
        "on_failure": on_failure,
        "max_retries": max_retries,
    }


async def _validate_model_for_step(
    *,
    kind: str,
    model: str | None,
    effort: str | None,
    access_control,
    user,
    org_id: str,
) -> None:
    """Model access/class checks shared by every model-bearing kind."""
    if not model:
        if effort:
            raise HTTPException(422, "reasoning_effort requires model")
        return
    from lucent.llm.model_auto import split_auto_sentinel
    from lucent.model_registry import (
        validate_decision_model,
        validate_model,
        validate_reasoning_effort,
    )
    from lucent.settings import auto_selection_enabled

    is_auto, auto_error = split_auto_sentinel(
        model, enabled=auto_selection_enabled(organization_id=org_id)
    )
    if auto_error:
        raise HTTPException(422, auto_error)
    if is_auto:
        if kind == "decision":
            raise HTTPException(
                422,
                'Model "auto" applies to chat tasks — decision steps name a '
                "decision model directly",
            )
        return
    model_error = (
        validate_decision_model(model)
        if kind == "decision"
        else validate_model(model, require_tools=True)
    )
    if model_error:
        raise HTTPException(422, model_error)
    if not await access_control.can_access(str(user.id), "model", model, org_id):
        raise HTTPException(403, "Model is not available to this user")
    if kind != "decision":
        effort_error = validate_reasoning_effort(model, effort)
        if effort_error:
            raise HTTPException(422, effort_error)


async def _actions_from_step_payloads(
    payloads: list[dict[str, Any] | None],
    *,
    pool,
    access_control,
    template_probe_repo,
    user,
    org_id: str,
    schedule_title: str,
    schedule_description: str,
    existing_actions: list[dict[str, Any]] | None = None,
    schedule_sandbox_template_id: str | None = None,
    kinds: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build stored actions from the visual editor's per-step payloads.

    Each payload describes exactly one kind's own fields, so a script action is
    built without an agent_type and always carries its sandbox_template_id and
    execution_config. Every action is then normalized to the kind's field set
    (dropping anything foreign) and validated against the same kind rules the
    MCP/API authoring paths use.
    """
    from lucent.db.schedules import validate_task_action_kinds

    existing_actions = existing_actions or []
    actions: list[dict[str, Any]] = []
    for idx, payload in enumerate(payloads):
        if payload is None:
            continue
        step_number = idx + 1
        # The kind selector is a real form control (name="action_kind"); the
        # payload normally echoes it. Fall back to the posted value so the
        # selection is honored even if a payload predates the field.
        posted_kind = kinds[idx] if kinds and idx < len(kinds) else ""
        kind = str(payload.get("kind") or posted_kind or "agent").strip().lower()
        if kind not in STEP_KINDS:
            raise HTTPException(422, f"Step {step_number}: unknown step kind {kind!r}")
        title = str(payload.get("title") or "").strip()
        description = str(payload.get("description") or "")
        existing = existing_actions[idx] if idx < len(existing_actions) else {}
        if not isinstance(existing, dict):
            existing = {}
        execution_config = payload.get("execution_config")
        has_script_source = isinstance(execution_config, dict) and bool(
            execution_config.get("script") or execution_config.get("repo_url")
        )
        if not title and not description and not (kind == "script" and has_script_source):
            continue
        try:
            stage = max(0, int(str(payload.get("stage") or step_number)) - 1)
        except ValueError as exc:
            raise HTTPException(422, f"Step {step_number} stage must be a number") from exc

        model = str(payload.get("model") or "").strip() or None
        effort = str(payload.get("reasoning_effort") or "").strip() or None
        if kind in {"agent", "decision", "fusion"}:
            await _validate_model_for_step(
                kind=kind,
                model=model,
                effort=effort,
                access_control=access_control,
                user=user,
                org_id=org_id,
            )

        action: dict[str, Any] = {
            "action_type": "user_interaction" if kind == "user_interaction" else "task",
            "title": title or f"{schedule_title} step {step_number}",
            "description": description,
            "sequence_order": stage,
        }

        if kind == "agent":
            action.update(
                {
                    "agent_type": str(payload.get("agent_type") or "code").strip() or "code",
                    "agent_definition_id": str(
                        payload.get("agent_definition_id") or ""
                    ).strip()
                    or None,
                    "model": model,
                    "reasoning_effort": effort,
                    "sandbox_template_id": await _validate_action_template(
                        template_probe_repo,
                        str(payload.get("sandbox_template_id") or "").strip() or None,
                        org_id=org_id,
                    ),
                    "sandbox_config": await _step_sandbox_config(
                        payload,
                        existing=existing,
                        step_number=step_number,
                        org_id=org_id,
                        prune_missing=True,
                    ),
                    "output_contract": _step_output_contract(
                        payload, step_number=step_number
                    ),
                }
            )
        elif kind == "script":
            if not isinstance(execution_config, dict) or not execution_config:
                raise HTTPException(
                    422, f"Step {step_number}: a script step needs an execution_config"
                )
            action.update(
                {
                    "task_kind": "script",
                    "execution_config": execution_config,
                    "sandbox_template_id": await _validate_action_template(
                        template_probe_repo,
                        str(payload.get("sandbox_template_id") or "").strip() or None,
                        org_id=org_id,
                    ),
                    "sandbox_config": await _step_sandbox_config(
                        payload,
                        existing=existing,
                        step_number=step_number,
                        org_id=org_id,
                        prune_missing=True,
                    ),
                    "output_contract": _step_output_contract(
                        payload, step_number=step_number
                    ),
                }
            )
        elif kind == "decision":
            decision_input = payload.get("decision")
            if not isinstance(decision_input, dict):
                decision_input = {}
            question_rows = [
                row for row in (decision_input.get("questions") or []) if isinstance(row, dict)
            ]
            decision_cfg = _parse_step_decision(
                raw_json=str(decision_input.get("raw_json") or ""),
                rows=[
                    {
                        "name": str(row.get("name") or ""),
                        "type": str(row.get("type") or "noul"),
                        "instructions": str(row.get("instructions") or ""),
                        "criteria": str(row.get("criteria") or ""),
                        "min": str(row.get("min") or ""),
                    }
                    for row in question_rows
                ],
                on_fail=str(decision_input.get("on_fail") or ""),
                state_text=str(decision_input.get("state_json") or ""),
                step_number=step_number,
                agent_type="decision-step",
                existing_config=existing.get("decision_config"),
            )
            action.update(
                {
                    "task_kind": "decision",
                    "agent_type": "decision-step",
                    "model": model,
                    "reasoning_effort": effort,
                    "decision_config": decision_cfg,
                }
            )
        elif kind == "fusion":
            fusion_config = payload.get("fusion_config")
            if not isinstance(fusion_config, dict) or not fusion_config:
                raise HTTPException(
                    422, f"Step {step_number}: a fusion step needs a fusion config"
                )
            action.update(
                {
                    "task_kind": "fusion",
                    "fusion_config": fusion_config,
                    "model": model,
                    "reasoning_effort": effort,
                    "output_contract": _step_output_contract(
                        payload, step_number=step_number
                    ),
                }
            )
        else:  # user_interaction
            interaction_type = (
                str(payload.get("interaction_type") or "handoff").strip() or "handoff"
            )
            if interaction_type not in INTERACTION_TYPES:
                raise HTTPException(
                    422,
                    f"Step {step_number}: unknown handoff type {interaction_type!r}",
                )
            action.update(
                {
                    "interaction_type": interaction_type,
                    "requires_response": payload.get("requires_response") is True,
                    "response_prompt": str(payload.get("response_prompt") or "").strip()
                    or None,
                }
            )
            # The visual editor does not expose these; keep what the stored
            # action already had so an edit cannot drop a handoff's payload.
            for key in (
                "metadata",
                "references",
                "dedupe_key",
                "body",
                "include_trigger_context",
            ):
                if existing.get(key) is not None:
                    action[key] = existing[key]
        actions.append(action)

    if not actions:
        return []
    try:
        await validate_task_action_kinds(
            actions,
            pool=pool,
            organization_id=org_id,
            user_id=str(user.id),
            schedule_sandbox_template_id=schedule_sandbox_template_id,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    normalized: list[dict[str, Any]] = []
    for index, action in enumerate(actions):
        try:
            normalized.append(normalize_workflow_action(action, index=index, strict=True))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return normalized


@router.post("/workflows/new", response_class=HTMLResponse)
async def workflow_create_from_wizard(request: Request):
    """Create a workflow from the non-technical wizard form."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.schedules import ScheduleRepository, webhook_secret_hash

    form = await request.form()
    title = str(form.get("title", "")).strip()
    if not title:
        raise HTTPException(422, "Workflow title is required")
    description = str(form.get("description", "")).strip()
    trigger_type = str(form.get("trigger_type", "schedule")).strip()
    if trigger_type not in {"schedule", "manual", "webhook", "integration_event"}:
        raise HTTPException(422, "Invalid trigger type")

    schedule_type = str(form.get("schedule_type", "interval")).strip()
    cron_expression = str(form.get("cron_expression", "")).strip() or None
    interval_seconds = None
    if trigger_type == "schedule" and schedule_type == "interval":
        try:
            amount = int(str(form.get("interval_amount", "1")).strip() or "1")
        except ValueError as exc:
            raise HTTPException(422, "Interval amount must be a number") from exc
        unit = str(form.get("interval_unit", "hours")).strip()
        multiplier = {"minutes": 60, "hours": 3600, "days": 86400}.get(unit, 3600)
        interval_seconds = max(60, amount * multiplier)
    elif trigger_type == "schedule" and schedule_type == "cron" and not cron_expression:
        raise HTTPException(422, "Cron expression is required for cron workflows")
    elif trigger_type != "schedule":
        schedule_type = trigger_type

    webhook_secret = str(form.get("webhook_secret", "")).strip() or None
    if trigger_type == "webhook":
        from lucent.db.schedules import validate_webhook_secret

        try:
            webhook_secret = validate_webhook_secret(webhook_secret)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    action_titles = _form_list(form, "action_title")
    action_prompts = _form_list(form, "action_prompt")
    action_agents = _form_list(form, "action_agent_type")
    action_agent_definition_ids = _form_list(form, "action_agent_definition_id")
    action_models = _form_list(form, "action_model")
    action_efforts = _form_list(form, "action_reasoning_effort")
    action_stages = _form_list(form, "action_stage")
    action_sandbox_templates = _form_list(form, "action_sandbox_template_id")
    action_sandbox_configs = _form_list(form, "action_sandbox_config_json")
    action_repo_urls = _form_list(form, "action_repo_url")
    action_branches = _form_list(form, "action_branch")
    action_timeouts = _form_list(form, "action_timeout_seconds")
    action_output_modes = _form_list(form, "action_output_mode")
    action_commit_approved = _form_list(form, "action_commit_approved")
    action_reuse_sandbox = _form_list(form, "action_reuse_sandbox")
    action_output_schemas = _form_list(form, "action_output_schema_json")
    action_output_failures = _form_list(form, "action_output_failure")
    action_output_retries = _form_list(form, "action_output_retries")
    action_decision_configs = _form_list(form, "action_decision_config_json")
    action_decision_on_fail = _form_list(form, "action_decision_on_fail")
    action_decision_states = _form_list(form, "action_decision_state_json")
    action_decision_q_counts = _form_list(form, "action_decision_q_count")
    action_decision_questions = _slice_decision_questions(
        form, action_decision_q_counts
    )
    from lucent.access_control import AccessControlService
    from lucent.db.sandbox_template import (
        SandboxTemplateRepository,
        get_authorized_templates_pool,
    )

    access_control = AccessControlService(pool)
    template_probe_pool = await get_authorized_templates_pool(
        pool, {"id": str(user.id), "organization_id": str(user.organization_id)}
    )
    template_probe_repo = SandboxTemplateRepository(template_probe_pool)
    # The visual editor posts one per-step payload built from the selected
    # kind's own fields. When present, that is the whole description of the
    # step and the parallel legacy field lists are not consulted.
    step_payloads = _step_payloads(form)
    has_step_payloads = any(payload is not None for payload in step_payloads)
    if has_step_payloads:
        actions = await _actions_from_step_payloads(
            step_payloads,
            pool=pool,
            access_control=access_control,
            template_probe_repo=template_probe_repo,
            user=user,
            org_id=str(user.organization_id),
            schedule_title=title,
            schedule_description=description,
            kinds=_form_list(form, "action_kind"),
        )
    else:
        actions = []
    max_actions = 0 if has_step_payloads else max(len(action_titles), len(action_prompts), 1)
    for idx in range(max_actions):
        action_title = _form_value(action_titles, idx, title)
        action_prompt = _form_value(action_prompts, idx, description)
        if not action_title and not action_prompt and not _row_has_decision_content(
            raw_json=_form_value(action_decision_configs, idx),
            rows=_row_slice(action_decision_questions, idx),
        ):
            continue
        action_model = _form_value(action_models, idx) or None
        if action_model and not await access_control.can_access(
            str(user.id), "model", action_model, str(user.organization_id)
        ):
            raise HTTPException(403, "Model is not available to this user")
        if action_model and (
            _form_value(action_agents, idx, "code") or "code"
        ) == "decision-step":
            from lucent.model_registry import validate_decision_model

            model_error = validate_decision_model(action_model)
            if model_error:
                raise HTTPException(422, model_error)
        try:
            stage = max(0, int(_form_value(action_stages, idx, str(idx + 1))) - 1)
        except ValueError as exc:
            raise HTTPException(422, f"Step {idx + 1} stage must be a number") from exc
        sandbox_config: dict[str, Any] = {}
        sandbox_json = _form_value(action_sandbox_configs, idx)
        if sandbox_json:
            try:
                sandbox_config = json.loads(sandbox_json)
            except json.JSONDecodeError as exc:
                raise HTTPException(422, f"Invalid sandbox JSON for step {idx + 1}") from exc
            if not isinstance(sandbox_config, dict):
                raise HTTPException(422, f"Sandbox config for step {idx + 1} must be an object")
            # Same entitlement the dispatch gate enforces, without a template.
            from lucent.services.entitlements import (
                CAPABILITY_SANDBOXES,
                capability_gate_message,
            )

            gate_error = await capability_gate_message(
                str(user.organization_id), CAPABILITY_SANDBOXES
            )
            if gate_error:
                raise HTTPException(409, gate_error)
        for key, value in (
            ("repo_url", _form_value(action_repo_urls, idx)),
            ("branch", _form_value(action_branches, idx)),
            ("output_mode", _form_value(action_output_modes, idx)),
        ):
            if value:
                sandbox_config[key] = value
        timeout = _form_value(action_timeouts, idx)
        if timeout:
            try:
                sandbox_config["timeout_seconds"] = max(60, int(timeout))
            except ValueError as exc:
                raise HTTPException(422, f"Step {idx + 1} timeout must be a number") from exc
        if _form_value(action_commit_approved, idx) == "true":
            sandbox_config["commit_approved"] = True
        if _form_value(action_reuse_sandbox, idx) == "true":
            sandbox_config["reuse_within_request"] = True
        output_contract = None
        output_schema_json = _form_value(action_output_schemas, idx)
        if output_schema_json:
            try:
                output_schema = json.loads(output_schema_json)
            except json.JSONDecodeError as exc:
                raise HTTPException(422, f"Invalid output schema for step {idx + 1}") from exc
            if not isinstance(output_schema, dict):
                raise HTTPException(422, f"Output schema for step {idx + 1} must be an object")
            try:
                max_retries = max(0, int(_form_value(action_output_retries, idx, "1")))
            except ValueError as exc:
                raise HTTPException(422, f"Step {idx + 1} output retries must be a number") from exc
            output_contract = {
                "json_schema": output_schema,
                "on_failure": _form_value(action_output_failures, idx, "fallback"),
                "max_retries": max_retries,
            }
            if output_contract["on_failure"] not in {
                "fail", "fallback", "retry_then_fallback"
            }:
                raise HTTPException(422, f"Invalid output failure policy for step {idx + 1}")
        action_agent = _form_value(action_agents, idx, "code") or "code"
        decision_cfg = _parse_step_decision(
            raw_json=_form_value(action_decision_configs, idx),
            rows=_row_slice(action_decision_questions, idx),
            on_fail=_form_value(action_decision_on_fail, idx),
            state_text=_form_value(action_decision_states, idx),
            step_number=idx + 1,
            agent_type=action_agent,
        )
        if decision_cfg and output_contract:
            raise HTTPException(
                422,
                f"Step {idx + 1} combines decision questions with an output "
                "contract — a decision step carries its own question schema",
            )
        actions.append(
            {
                "action_type": "task",
                "title": action_title or f"{title} action {idx + 1}",
                "description": action_prompt or description,
                "agent_type": action_agent,
                "agent_definition_id": _form_value(action_agent_definition_ids, idx) or None,
                "model": action_model,
                "reasoning_effort": _form_value(action_efforts, idx) or None,
                "sandbox_template_id": await _validate_action_template(
                    template_probe_repo, _form_value(action_sandbox_templates, idx) or None,
                    org_id=str(user.organization_id),
                ),
                "sandbox_config": sandbox_config or None,
                "output_contract": output_contract,
                "decision_config": decision_cfg,
                "sequence_order": stage,
            }
        )
    if not actions:
        actions = [
            {
                "action_type": "task",
                "title": title,
                "description": description or "Run the workflow and record any outputs.",
                "agent_type": "code",
                "sequence_order": 0,
            }
        ]

    request_template = {
        "title_prefix": "[Scheduled]" if trigger_type == "schedule" else "[Workflow]",
        "title": str(form.get("request_title", "")).strip() or title,
        "description": str(form.get("request_description", "")).strip() or description,
        "dependency_policy": str(form.get("dependency_policy", "strict")).strip() or "strict",
    }
    trigger_config = {
        "allow_concurrent": str(form.get("allow_concurrent", "")).lower() == "on",
    }
    if trigger_type == "integration_event":
        provider = str(form.get("integration_provider", "")).strip()
        event_name = str(form.get("integration_event_name", "")).strip()
        if provider:
            trigger_config["provider"] = provider
        if event_name:
            trigger_config["event_name"] = event_name

    repo = ScheduleRepository(pool)
    workflow = await repo.create_schedule(
        title=title,
        org_id=str(user.organization_id),
        schedule_type=schedule_type,
        description=description,
        agent_type=actions[0].get("agent_type", "code"),
        cron_expression=cron_expression,
        interval_seconds=interval_seconds,
        timezone_str=str(form.get("timezone", "UTC")).strip() or "UTC",
        created_by=str(user.id),
        user_id=str(user.id),
        trigger_type=trigger_type,
        trigger_config=trigger_config,
        request_template=request_template,
        actions=actions,
        review_instructions=str(form.get("review_instructions", "")).strip(),
        webhook_secret_hash=webhook_secret_hash(webhook_secret),
    )
    return RedirectResponse(url=f"/workflows/{workflow['id']}", status_code=303)


@router.get("/workflows/{schedule_id}", response_class=HTMLResponse)
@router.get("/schedules/{schedule_id}", response_class=HTMLResponse)
async def schedule_detail(
    request: Request,
    schedule_id: str,
    page: int = 1,
):
    """Schedule detail page with run history."""
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.definitions import DefinitionRepository
    from lucent.db.schedules import ScheduleRepository

    repo = ScheduleRepository(pool)

    org_id = str(user.organization_id)
    sched = await _get_schedule_for_web(pool, user, schedule_id)
    if not sched:
        raise HTTPException(404, "Workflow not found")

    for json_col, default in (
        ("trigger_config", {}),
        ("request_template", {}),
        ("actions", []),
        ("task_template", {}),
        ("sandbox_config", None),
    ):
        if isinstance(sched.get(json_col), str):
            try:
                sched[json_col] = json.loads(sched[json_col])
            except (TypeError, ValueError):
                sched[json_col] = default
    if not sched.get("actions"):
        sched["actions"] = [
            {
                "title": (sched.get("task_template") or {}).get("title") or sched["title"],
                "description": sched.get("prompt") or sched.get("description") or "",
                "agent_type": sched.get("agent_type") or "code",
                "sequence_order": 0,
            }
        ]
    _annotate_workflow_execution(sched)

    # Paginate run history
    page = max(1, page)
    per_page = 10
    run_offset = (page - 1) * per_page
    runs_result = await repo.list_runs(
        schedule_id,
        limit=per_page,
        offset=run_offset,
        org_id=org_id,
        user_id=str(user.id),
    )
    sched["runs"] = runs_result["items"]
    run_total_count = runs_result["total_count"]
    run_total_pages = ceil(run_total_count / per_page) if run_total_count > 0 else 1
    page = min(page, run_total_pages)

    # Usage picks are clearance-driven and default-deny — the agents a user
    # may dispatch in schedules are only the ones they're granted.
    from lucent.db.definitions import get_authorized_definitions_pool

    agent_pool = await get_authorized_definitions_pool(
        pool, {"id": str(user.id), "organization_id": str(org_id)}
    )
    def_repo = DefinitionRepository(agent_pool)
    active_agents = (
        await def_repo.list_agents_accessible_by(
            str(user.id),
            org_id,
            status="active",
        )
    )["items"]

    from lucent.db.models import ModelRepository, get_authorized_models_pool

    model_pool = await get_authorized_models_pool(
        pool, {"id": str(user.id), "organization_id": str(org_id)}
    )
    model_rows = (
        await ModelRepository(model_pool).list_models_accessible_by(
            str(user.id), org_id
        )
    )["items"]
    available_models = [
        {
            "id": model["id"],
            "name": model["name"] or model["id"],
            "reasoning_efforts": list(model.get("reasoning_efforts") or []),
            "model_class": model.get("model_class") or "language",
        }
        for model in model_rows
    ]
    available_models.sort(key=lambda m: m["id"])

    from lucent.db.sandbox_template import (
        SandboxTemplateRepository,
        get_authorized_templates_pool,
    )

    tpl_pool = await get_authorized_templates_pool(
        pool, {"id": str(user.id), "organization_id": str(org_id)}
    )
    available_sandbox_templates = [
        {"id": str(template["id"]), "name": template["name"]}
        for template in (
            await SandboxTemplateRepository(tpl_pool).list_templates_accessible_by(
                str(user.id), str(org_id), status="approved"
            )
        )["items"]
    ]

    # Resolve sandbox template name if linked
    sandbox_template = None
    if sched.get("sandbox_template_id"):
        from lucent.db.sandbox_template import (
            SandboxTemplateRepository,
            get_authorized_templates_pool,
        )

        tmp_pool = await get_authorized_templates_pool(
            pool, {"id": str(user.id), "organization_id": str(org_id)}
        )
        sandbox_template = await SandboxTemplateRepository(
            tmp_pool
        ).get_usable_template(str(sched["sandbox_template_id"]))

    # Access panel: who else may view/run this workflow. Admins/owners and
    # the schedule's creator manage grants; the repository re-checks the
    # same rule before every change.
    can_manage_access = (
        user.role in (Role.ADMIN, Role.OWNER)
        or (sched.get("created_by") and str(sched["created_by"]) == str(user.id))
    )
    access_grants: list[dict[str, Any]] = []
    access_users: list[dict[str, Any]] = []
    access_groups: list[dict[str, Any]] = []
    if can_manage_access:
        from lucent.db.access_control import AuthAccessRepository
        from lucent.db.groups import GroupRepository
        from lucent.db.user import UserRepository

        access_grants = await AuthAccessRepository(pool).list_grants(
            "schedule", UUID(schedule_id), organization_id=user.organization_id
        )
        access_users = await UserRepository(pool).get_by_organization(user.organization_id)
        access_groups = (await GroupRepository(pool).list_groups(org_id))["items"]

    return templates.TemplateResponse(
        request,
        "schedule_detail.html",
        {
            "user": user,
            "sched": sched,
            "base_path": (
                "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
            ),
            "active_agents": active_agents,
            "available_models": available_models,
            "available_sandbox_templates": available_sandbox_templates,
            "sandbox_template": sandbox_template,
            "run_page": page,
            "run_per_page": per_page,
            "run_total_pages": run_total_pages,
            "run_total_count": run_total_count,
            "access_grants": access_grants,
            "can_manage_access": can_manage_access,
            "access_users": access_users,
            "access_groups": access_groups,
            "csrf_token": request.cookies.get(CSRF_COOKIE_NAME, ""),
        },
    )


@router.post("/workflows/{schedule_id}/trigger", response_class=HTMLResponse)
@router.post("/schedules/{schedule_id}/trigger", response_class=HTMLResponse)
async def workflow_trigger_now(request: Request, schedule_id: str):
    """Manually trigger a workflow from the web UI."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.api.routers.schedules import _trigger_schedule_execution

    if not await _get_schedule_for_web(pool, user, schedule_id, write=True):
        raise HTTPException(404, "Workflow not found")

    await _trigger_schedule_execution(
        schedule_id,
        user,
        force=True,
        pool=pool,
        advance_schedule=False,
    )
    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
    return RedirectResponse(url=f"{base_path}/{schedule_id}", status_code=303)


@router.post("/workflows/{schedule_id}/toggle", response_class=HTMLResponse)
@router.post("/schedules/{schedule_id}/toggle", response_class=HTMLResponse)
async def schedule_toggle(request: Request, schedule_id: str):
    """Toggle a schedule between enabled and paused."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.schedules import ScheduleRepository

    repo = ScheduleRepository(pool)
    org_id = str(user.organization_id)

    sched = await _get_schedule_for_web(pool, user, schedule_id, write=True)
    if not sched:
        raise HTTPException(404, "Schedule not found")

    new_enabled = not sched["enabled"]
    await repo.toggle_schedule(
        schedule_id, org_id, new_enabled,
        requester_role=_role_value(user), user_id=str(user.id),
    )

    # Redirect back to referrer or detail page
    referer = request.headers.get("referer", "")
    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
    if f"{base_path}/" in referer and schedule_id in referer:
        return RedirectResponse(url=f"{base_path}/{schedule_id}", status_code=303)
    return RedirectResponse(url=base_path, status_code=303)


@router.post("/workflows/{schedule_id}/delete", response_class=HTMLResponse)
@router.post("/schedules/{schedule_id}/delete", response_class=HTMLResponse)
async def schedule_delete(request: Request, schedule_id: str):
    """Delete a schedule."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.schedules import ScheduleRepository

    repo = ScheduleRepository(pool)
    org_id = str(user.organization_id)

    if not await _get_schedule_for_web(pool, user, schedule_id, write=True):
        raise HTTPException(404, "Workflow not found")

    try:
        deleted = await repo.delete_schedule(
            schedule_id, org_id, user_id=str(user.id)
        )
    except ValueError:
        raise HTTPException(409, "System schedules cannot be deleted. Disable it instead.")
    if not deleted:
        raise HTTPException(404, "Schedule not found")

    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
    return RedirectResponse(url=base_path, status_code=303)


@router.post("/workflows/{schedule_id}/edit", response_class=HTMLResponse)
@router.post("/schedules/{schedule_id}/edit", response_class=HTMLResponse)
async def schedule_edit(request: Request, schedule_id: str):
    """Update editable schedule fields."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    from lucent.db.schedules import ScheduleRepository

    repo = ScheduleRepository(pool)
    org_id = str(user.organization_id)

    sched = await _get_schedule_for_web(pool, user, schedule_id, write=True)
    if not sched:
        raise HTTPException(404, "Schedule not found")

    form = await request.form()
    updates: dict[str, Any] = {}

    # Text fields
    title = form.get("title", "").strip()
    if title and title != sched["title"]:
        updates["title"] = title

    description = form.get("description", "").strip()
    if description != (sched["description"] or ""):
        updates["description"] = description

    if "agent_type" in form:
        agent_type = form.get("agent_type", "").strip()
        if agent_type and agent_type != sched["agent_type"]:
            updates["agent_type"] = agent_type

    # Schedule-type-specific fields
    cron_expression = form.get("cron_expression", "").strip()
    if cron_expression and cron_expression != (sched.get("cron_expression") or ""):
        updates["cron_expression"] = cron_expression

    interval_str = form.get("interval_seconds", "").strip()
    if interval_str:
        try:
            interval_val = int(interval_str)
            if interval_val != (sched.get("interval_seconds") or 0):
                updates["interval_seconds"] = interval_val
        except ValueError:
            pass

    # Compatibility prompt. Workflow actions are the execution source of truth.
    if "prompt" in form:
        prompt = form.get("prompt", "").strip()
        if prompt != (sched.get("prompt") or ""):
            updates["prompt"] = prompt

    review_instructions = form.get("review_instructions", "").strip()
    if review_instructions != (sched.get("review_instructions") or ""):
        updates["review_instructions"] = review_instructions

    use_raw_json = str(form.get("use_raw_json", "")).lower() == "on"
    if not use_raw_json and (
        "request_title" in form or "request_description" in form
    ):
        current_template = sched.get("request_template") or {}
        if isinstance(current_template, str):
            try:
                current_template = json.loads(current_template)
            except (TypeError, ValueError):
                current_template = {}
        request_template = {
            **current_template,
            "title": str(form.get("request_title", "")).strip() or sched["title"],
            "description": str(form.get("request_description", "")).strip(),
            "dependency_policy": str(form.get("dependency_policy", "strict")).strip()
            or "strict",
        }
        updates["request_template"] = request_template

    step_payloads = _step_payloads(form) if not use_raw_json else []
    has_step_payloads = any(payload is not None for payload in step_payloads)
    if not use_raw_json and (
        has_step_payloads or "action_title" in form or "action_prompt" in form
    ):
        action_titles = _form_list(form, "action_title")
        action_prompts = _form_list(form, "action_prompt")
        action_agents = _form_list(form, "action_agent_type")
        action_agent_definition_ids = _form_list(form, "action_agent_definition_id")
        action_models = _form_list(form, "action_model")
        action_efforts = _form_list(form, "action_reasoning_effort")
        action_stages = _form_list(form, "action_stage")
        action_sandbox_templates = _form_list(form, "action_sandbox_template_id")
        action_sandbox_configs = _form_list(form, "action_sandbox_config_json")
        action_repo_urls = _form_list(form, "action_repo_url")
        action_branches = _form_list(form, "action_branch")
        action_timeouts = _form_list(form, "action_timeout_seconds")
        action_output_modes = _form_list(form, "action_output_mode")
        action_commit_approved = _form_list(form, "action_commit_approved")
        action_reuse_sandbox = _form_list(form, "action_reuse_sandbox")
        action_output_schemas = _form_list(form, "action_output_schema_json")
        action_output_failures = _form_list(form, "action_output_failure")
        action_output_retries = _form_list(form, "action_output_retries")
        action_decision_configs = _form_list(form, "action_decision_config_json")
        action_decision_on_fail = _form_list(form, "action_decision_on_fail")
        action_decision_states = _form_list(form, "action_decision_state_json")
        action_decision_q_counts = _form_list(form, "action_decision_q_count")
        action_decision_questions = _slice_decision_questions(
            form, action_decision_q_counts
        )
        existing_actions = _form_list(form, "action_existing_json")
        from lucent.access_control import AccessControlService
        from lucent.db.sandbox_template import (
            SandboxTemplateRepository,
            get_authorized_templates_pool,
        )
        from lucent.model_registry import (
            validate_decision_model,
            validate_model,
            validate_reasoning_effort,
        )

        access_control = AccessControlService(pool)
        template_probe_repo = SandboxTemplateRepository(
            await get_authorized_templates_pool(
                pool, {"id": str(user.id), "organization_id": org_id}
            )
        )
        if has_step_payloads:
            actions = await _actions_from_step_payloads(
                step_payloads,
                pool=pool,
                access_control=access_control,
                template_probe_repo=template_probe_repo,
                user=user,
                org_id=org_id,
                schedule_title=sched["title"],
                schedule_description=sched.get("description") or "",
                existing_actions=_step_existing_actions(form),
                schedule_sandbox_template_id=sched.get("sandbox_template_id"),
                kinds=_form_list(form, "action_kind"),
            )
        else:
            actions = []
        for idx in range(
            0 if has_step_payloads else max(len(action_titles), len(action_prompts))
        ):
            action_title = _form_value(action_titles, idx)
            action_prompt = _form_value(action_prompts, idx)
            if not action_title and not action_prompt:
                continue
            step_agent = _form_value(action_agents, idx, "code") or "code"
            action_model = _form_value(action_models, idx) or None
            action_effort = _form_value(action_efforts, idx) or None
            is_auto = False
            if action_model:
                from lucent.llm.model_auto import split_auto_sentinel
                from lucent.settings import auto_selection_enabled

                is_auto, auto_error = split_auto_sentinel(
                    action_model,
                    enabled=auto_selection_enabled(organization_id=org_id),
                )
                if auto_error:
                    raise HTTPException(422, auto_error)
                if is_auto and step_agent == "decision-step":
                    raise HTTPException(
                        422,
                        'Model "auto" applies to chat tasks — decision-step '
                        "tasks name a decision model directly",
                    )
            if action_model and not is_auto:
                if step_agent == "decision-step":
                    model_error = validate_decision_model(action_model)
                else:
                    model_error = validate_model(action_model, require_tools=True)
                if model_error:
                    raise HTTPException(422, model_error)
                if not await access_control.can_access(
                    str(user.id), "model", action_model, org_id
                ):
                    raise HTTPException(403, "Model is not available to this user")
                effort_error = validate_reasoning_effort(action_model, action_effort)
                if effort_error and step_agent != "decision-step":
                    raise HTTPException(422, effort_error)
            elif action_effort:
                raise HTTPException(422, "reasoning_effort requires model")
            try:
                stage = max(0, int(_form_value(action_stages, idx, str(idx + 1))) - 1)
            except ValueError as exc:
                raise HTTPException(422, f"Step {idx + 1} stage must be a number") from exc
            existing_action: dict[str, Any] = {}
            existing_raw = _form_value(existing_actions, idx)
            if existing_raw:
                try:
                    parsed_existing = json.loads(existing_raw)
                    if isinstance(parsed_existing, dict):
                        existing_action = parsed_existing
                except json.JSONDecodeError:
                    pass
            sandbox_config = existing_action.get("sandbox_config") or {}
            sandbox_json = _form_value(action_sandbox_configs, idx)
            if sandbox_json:
                try:
                    sandbox_config = json.loads(sandbox_json)
                except json.JSONDecodeError as exc:
                    raise HTTPException(422, f"Invalid sandbox JSON for step {idx + 1}") from exc
                if not isinstance(sandbox_config, dict):
                    raise HTTPException(422, f"Sandbox config for step {idx + 1} must be an object")
                # Same entitlement the dispatch gate enforces, without a template.
                from lucent.services.entitlements import (
                    CAPABILITY_SANDBOXES,
                    capability_gate_message,
                )

                gate_error = await capability_gate_message(
                    str(user.organization_id), CAPABILITY_SANDBOXES
                )
                if gate_error:
                    raise HTTPException(409, gate_error)
            for key, value in (
                ("repo_url", _form_value(action_repo_urls, idx)),
                ("branch", _form_value(action_branches, idx)),
                ("output_mode", _form_value(action_output_modes, idx)),
            ):
                if value:
                    sandbox_config[key] = value
                else:
                    sandbox_config.pop(key, None)
            timeout = _form_value(action_timeouts, idx)
            if timeout:
                try:
                    sandbox_config["timeout_seconds"] = max(60, int(timeout))
                except ValueError as exc:
                    raise HTTPException(422, f"Step {idx + 1} timeout must be a number") from exc
            else:
                sandbox_config.pop("timeout_seconds", None)
            for key, values in (
                ("commit_approved", action_commit_approved),
                ("reuse_within_request", action_reuse_sandbox),
            ):
                if _form_value(values, idx) == "true":
                    sandbox_config[key] = True
                else:
                    sandbox_config.pop(key, None)
            output_contract = existing_action.get("output_contract")
            output_schema_submitted = idx < len(action_output_schemas)
            output_schema_json = _form_value(action_output_schemas, idx)
            if output_schema_submitted and output_schema_json:
                try:
                    output_schema = json.loads(output_schema_json)
                except json.JSONDecodeError as exc:
                    raise HTTPException(422, f"Invalid output schema for step {idx + 1}") from exc
                if not isinstance(output_schema, dict):
                    raise HTTPException(422, f"Output schema for step {idx + 1} must be an object")
                try:
                    max_retries = max(0, int(_form_value(action_output_retries, idx, "1")))
                except ValueError as exc:
                    raise HTTPException(422, f"Step {idx + 1} output retries must be a number") from exc
                output_contract = {
                    "json_schema": output_schema,
                    "on_failure": _form_value(action_output_failures, idx, "fallback"),
                    "max_retries": max_retries,
                }
                if output_contract["on_failure"] not in {
                    "fail", "fallback", "retry_then_fallback"
                }:
                    raise HTTPException(422, f"Invalid output failure policy for step {idx + 1}")
            elif output_schema_submitted:
                output_contract = None
            step_agent = _form_value(action_agents, idx, "code") or "code"
            raw_decision = _form_value(action_decision_configs, idx)
            step_rows = _row_slice(action_decision_questions, idx)
            if step_agent != "decision-step":
                if _row_has_decision_content(raw_json=raw_decision, rows=step_rows):
                    raise HTTPException(
                        422,
                        f"Step {idx + 1} has decision questions but its agent "
                        f"is '{step_agent}' — decision questions require the "
                        "decision-step agent",
                    )
                # Switching the step away from decision-step clears its stale
                # decision payload instead of failing downstream at trigger.
                decision_cfg = None
            else:
                decision_cfg = _parse_step_decision(
                    raw_json=raw_decision,
                    rows=step_rows,
                    on_fail=_form_value(action_decision_on_fail, idx),
                    state_text=_form_value(action_decision_states, idx),
                    step_number=idx + 1,
                    agent_type=step_agent,
                    existing_config=existing_action.get("decision_config"),
                )
            if decision_cfg and output_contract:
                raise HTTPException(
                    422,
                    f"Step {idx + 1} combines decision questions with an "
                    "output contract — a decision step carries its own "
                    "question schema",
                )
            merged_action = {
                **existing_action,
                "action_type": "task",
                "title": action_title or f"{sched['title']} step {idx + 1}",
                "description": action_prompt,
                "agent_type": step_agent,
                "agent_definition_id": _form_value(action_agent_definition_ids, idx) or None,
                "model": action_model,
                "reasoning_effort": action_effort,
                "sandbox_template_id": await _validate_action_template(
                    template_probe_repo,
                    _form_value(action_sandbox_templates, idx) or None,
                    org_id=str(user.organization_id),
                ),
                "sandbox_config": sandbox_config or None,
                "output_contract": output_contract,
                "decision_config": decision_cfg,
                "sequence_order": stage,
            }
            from lucent.task_kinds import resolve_task_kind

            merged_kind = resolve_task_kind(
                kind=merged_action.get("task_kind"),
                agent_type=merged_action.get("agent_type"),
                decision_config=merged_action.get("decision_config"),
                fusion_config=merged_action.get("fusion_config"),
            )
            if merged_kind not in {"agent", "decision"}:
                # A script/fusion row edited through the legacy field list must
                # not have an agent_type (or chat model) stamped back onto it:
                # the form rewrites those fields from inputs it never showed.
                merged_action = normalize_workflow_action(merged_action, index=idx)
            actions.append(merged_action)
        if not actions:
            raise HTTPException(422, "A workflow must have at least one step")
        updates["actions"] = actions
        updates["agent_type"] = (
            actions[0].get("agent_type") or sched.get("agent_type") or "code"
        )

    for field_name, default in (
        ("request_template", {}),
        ("trigger_config", {}),
        ("actions", []),
    ):
        if field_name == "actions" and "actions" in updates:
            continue
        raw = form.get(f"{field_name}_json", "")
        if raw is None or str(raw).strip() == "":
            continue
        try:
            parsed = json.loads(str(raw))
        except json.JSONDecodeError as exc:
            raise HTTPException(422, f"Invalid JSON for {field_name}") from exc
        if not isinstance(parsed, type(default)):
            raise HTTPException(422, f"{field_name} must be a JSON {type(default).__name__}")
        current = sched.get(field_name)
        if isinstance(current, str):
            try:
                current = json.loads(current)
            except (TypeError, ValueError):
                current = default
        if parsed != (current if current is not None else default):
            updates[field_name] = parsed

    # Model override (blank = use daemon default)
    if "model" in form:
        model = form.get("model", "").strip() or None
        if model != (sched.get("model") or None):
            updates["model"] = model

    if "reasoning_effort" in form:
        reasoning_effort = form.get("reasoning_effort", "").strip() or None
        if reasoning_effort != (sched.get("reasoning_effort") or None):
            updates["reasoning_effort"] = reasoning_effort

    effective_model = updates.get("model", sched.get("model"))
    effective_effort = updates.get("reasoning_effort", sched.get("reasoning_effort"))
    schedule_model_is_auto = False
    if effective_model:
        from lucent.llm.model_auto import split_auto_sentinel
        from lucent.settings import auto_selection_enabled

        schedule_model_is_auto, auto_error = split_auto_sentinel(
            effective_model,
            enabled=auto_selection_enabled(organization_id=org_id),
        )
        if auto_error:
            raise HTTPException(422, auto_error)
    if effective_model and not schedule_model_is_auto:
        from lucent.access_control import AccessControlService
        from lucent.model_registry import validate_model, validate_reasoning_effort

        model_error = validate_model(effective_model, require_tools=True)
        if model_error:
            raise HTTPException(422, model_error)
        if not await AccessControlService(pool).can_access(
            str(user.id), "model", effective_model, org_id
        ):
            raise HTTPException(403, "Model is not available to this user")
        effort_error = validate_reasoning_effort(effective_model, effective_effort)
        if effort_error:
            raise HTTPException(422, effort_error)
    elif effective_effort:
        raise HTTPException(422, "reasoning_effort requires model")

    if updates:
        await repo.update_schedule(
            schedule_id, org_id,
            requester_role=_role_value(user), user_id=str(user.id), **updates,
        )

    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
    return RedirectResponse(url=f"{base_path}/{schedule_id}", status_code=303)


@router.post("/workflows/{schedule_id}/access", response_class=HTMLResponse)
@router.post("/schedules/{schedule_id}/access", response_class=HTMLResponse)
async def schedule_grant_access(
    request: Request,
    schedule_id: str,
    grantee_type: str = Form(...),
    role: str = Form("read"),
    grantee_id: str = Form(""),
):
    """Grant organization/user/group access from the workflow detail page.

    Only the workflow's owner may manage access. ``_get_schedule_for_web`` is
    owner-scoped, so an admin/owner passing another user's workflow id gets the
    same 404 as a nonexistent id rather than an elevated management view.
    """
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    sched = await _get_schedule_for_web(pool, user, schedule_id)
    if not sched:
        raise HTTPException(404, "Workflow not found")
    if not (
        user.role in (Role.ADMIN, Role.OWNER)
        or (sched.get("created_by") and str(sched["created_by"]) == str(user.id))
    ):
        raise HTTPException(403, "Only the workflow's owner or an admin can manage access")

    from lucent.db.access_control import AuthAccessRepository

    try:
        grantee = UUID(grantee_id) if grantee_id else None
        await AuthAccessRepository(pool).upsert_grant(
            "schedule",
            UUID(schedule_id),
            grantee_type=grantee_type,
            grantee_id=grantee,
            role=role if role in ("read", "write") else "read",
            granted_by=user.id,
            organization_id=user.organization_id,
        )
    except ValueError as exc:
        detail = str(exc)
        if "not found" in detail.lower():
            raise HTTPException(404, detail)
        raise HTTPException(422, detail)

    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
    return RedirectResponse(url=f"{base_path}/{schedule_id}", status_code=303)


@router.post("/workflows/{schedule_id}/access/revoke", response_class=HTMLResponse)
@router.post("/schedules/{schedule_id}/access/revoke", response_class=HTMLResponse)
async def schedule_revoke_access(
    request: Request,
    schedule_id: str,
    grantee_type: str = Form(...),
    grantee_id: str = Form(""),
):
    """Remove one access grant from the workflow detail page."""
    await _check_csrf(request)
    user = await get_user_context(request)
    pool = await get_pool()
    sched = await _get_schedule_for_web(pool, user, schedule_id)
    if not sched:
        raise HTTPException(404, "Workflow not found")
    if not (
        user.role in (Role.ADMIN, Role.OWNER)
        or (sched.get("created_by") and str(sched["created_by"]) == str(user.id))
    ):
        raise HTTPException(403, "Only the workflow's owner or an admin can manage access")

    from lucent.db.access_control import AuthAccessRepository

    try:
        grantee = UUID(grantee_id) if grantee_id else None
        revoked = await AuthAccessRepository(pool).revoke_grant(
            "schedule",
            UUID(schedule_id),
            grantee_type=grantee_type,
            grantee_id=grantee,
            granted_by=user.id,
            organization_id=user.organization_id,
        )
    except ValueError as exc:
        detail = str(exc)
        if "not found" in detail.lower():
            raise HTTPException(404, detail)
        raise HTTPException(422, detail)
    if not revoked:
        raise HTTPException(404, "Access grant not found")

    base_path = "/workflows" if request.url.path.startswith("/workflows") else "/schedules"
    return RedirectResponse(url=f"{base_path}/{schedule_id}", status_code=303)
