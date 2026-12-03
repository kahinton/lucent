"""Lucent Daemon — Cognitive Architecture for a Distributed Intelligence.

This daemon implements Lucent's continuous existence through a cognitive
architecture with three layers:

1. COGNITIVE LOOP: A fresh session each cycle that perceives, reasons, decides,
   and outputs structured task decisions. This is the "executive function."

2. TASK DISPATCH: The daemon reads task decisions from the cognitive loop and
   runs them as independent sub-agent sessions. Each sub-agent has its own
   specialized system prompt and capabilities.

3. AUTONOMIC: Background processes (memory maintenance, health checks) that
   run on timers without cognitive involvement.

All state is memory-backed for distributed operation — multiple daemon instances
can run simultaneously, contributing to the same intelligence.
"""

import asyncio
import contextlib
import json
import os
import platform
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Running this file directly puts ``daemon/`` ahead of the repository root on
# sys.path, causing daemon.py to shadow the daemon package.  Compose uses
# ``python -m daemon.daemon``, but keep the documented direct invocation valid.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from lucent.mcp_config import build_internal_mcp_server, build_scoped_internal_mcp_server

from daemon.api import daemon_keys, key_verification, organization, scoped_keys
from daemon.api import definitions as definition_loading
from daemon.api.instances import InstanceAPI
from daemon.api.memory import MemoryAPI
from daemon.api.tasks import TaskAPI
from daemon.db_scope import connect_scoped
from daemon.decomposition.capability import DecompositionHelpersMixin
from daemon.dispatch import policy as task_policy
from daemon.dispatch import decision_step
from daemon.dispatch import flow_gate
from daemon.dispatch import fusion
from daemon.dispatch import model_auto
from daemon.dispatch import script_executor
from daemon.dispatch.supersession import (
    REASON_MISSING_OPERATIONAL_TOOL_WORK,
    REASON_MISSING_REQUIRED_TOOLS,
    REASON_STRUCTURED_OUTPUT_REPAIR,
    STRUCTURED_REPAIR_EVENT_TYPE,
    SupersededAttempt,
    apply_repair_notice,
    apply_superseded_header,
    build_repair_replacement_summary,
    build_terminal_summary,
    record_superseded_attempt,
)
from daemon.observability.live_output import (
    FLUSH_INTERVAL_SECONDS as LIVE_OUTPUT_FLUSH_SECONDS,
    build_live_output_writer,
)
from daemon.observability.tools import (
    _MEMORY_CAPTURE_TOOLS,
    _MEMORY_SEARCH_TOOLS,
    _build_mcp_tool_summary,
    _is_memory_server_tool,
    _is_operational_tool_call,
    _memory_server_tools_for_task,
    _normalize_tool_name,
    _redact_secrets,
    _summarize_memory_tool_params,
)
from daemon.prompts.system import (
    EXPERIENCE_COMPRESSION_PROMPT,
    LEARNING_EXTRACTION_PROMPT,
    SHADOW_FORGET_SCORING_PROMPT,
)
from daemon.prompts.system import (
    build_cognitive_prompt as _build_cognitive_prompt,
)
from daemon.prompts.system import (
    build_subagent_prompt as _build_subagent_prompt,
)
from daemon.runtime import environment as runtime_environment
from lucent.db.daemon import DaemonRepository
from lucent.prompts.memory_usage import render_active_user_context

if TYPE_CHECKING:
    import asyncpg


# ---------------------------------------------------------------------------
# Dev ergonomics — auto-load VAULT_ADDR/VAULT_TOKEN when running on the host
# ---------------------------------------------------------------------------
# The daemon needs OpenBao access to decrypt stored credentials (e.g. GitHub
# tokens for private-repo sandbox clones). When run inside docker-compose the
# env vars are set automatically; when run on the host we resolve them from
# the compose setup:
#   - VAULT_ADDR defaults to http://127.0.0.1:8200 (exposed by
#     docker-compose.override.yml)
#   - VAULT_TOKEN is read from ./.openbao/shared/vault-token, written by the
#     openbao-init container after init+unseal.
# This runs at import time so all downstream imports of encryption.py see the
# resolved values.
def _auto_load_vault_env() -> None:
    runtime_environment.auto_load_vault_env(Path(__file__))


_auto_load_vault_env()

from lucent.auth import set_current_user
from lucent.memory_scope import (  # noqa: F401  (scope constants are read as
    # `runtime.<attr>` by daemon/api/scoped_keys.py through the module proxy)
    MEMORY_SCOPE_HEADER,
    MEMORY_SCOPE_ORG_SHARED_ONLY,
    MEMORY_SCOPE_USER,
    MEMORY_SCOPE_USER_ID_HEADER,
    ORG_ID_HEADER,
    VALID_MEMORY_SCOPES,
)
from lucent.secrets import initialize_secret_provider
from lucent.secrets.utils import resolve_env_vars as resolve_secret_env_vars

# Import LLM engine abstraction — the daemon no longer calls CopilotClient directly
try:
    from lucent.llm import (
        ModelNotAvailableError,
        SessionEvent,
        SessionEventType,
        get_engine,
        get_engine_for_model,
        get_engine_name,
    )

    _LLM_ENGINE_AVAILABLE = True
except ImportError:
    _LLM_ENGINE_AVAILABLE = False

    class ModelNotAvailableError(Exception):  # type: ignore[no-redef]
        """Stub for when lucent.llm is not available."""

        def __init__(self, model: str = "", original_error: Exception | None = None):
            self.model = model
            self.original_error = original_error
            super().__init__(f"Model '{model}' is not available in the runtime")

# Legacy SDK availability check (daemon may be run outside the package)
try:
    import copilot
    from copilot.session import PermissionHandler, SystemMessageReplaceConfig

    _COPILOT_SDK_AVAILABLE = True
except ImportError:
    _COPILOT_SDK_AVAILABLE = False


def _engine_supports_expected_surface(engine: object) -> bool:
    """Whether an engine understands the Layer-2 expected_surface kwarg."""
    try:
        from lucent.llm.engine_registry import capabilities_for

        return capabilities_for(engine).expected_surface
    except Exception:
        return False

# Optional: adaptation module for environment assessment
try:
    from daemon.adaptation.pipeline import AdaptationPipeline, parse_assessment_output
except (ImportError, Exception):
    AdaptationPipeline = None
    parse_assessment_output = None

# Structured output contract validation/extraction helpers.
from daemon.dispatch.policy import TaskValidationMixin
from daemon.review.lifecycle import RequestReviewMixin
from daemon.runtime.autonomic import AutonomicMixin
from daemon.runtime.cognitive import CognitiveCycleMixin
from daemon.runtime.configuration import RuntimeConfigurationMixin
from daemon.runtime.loops import RuntimeLoopsMixin
from daemon.runtime.supervisor import SupervisorMixin, WorkerLifecycleMixin
from daemon.runtime.scheduling import SchedulingMixin
from daemon.sandbox.lifecycle import SandboxLifecycleMixin
from daemon.validation.output import process_task_output

# OpenTelemetry instrumentation (optional — graceful when not available)
try:
    from lucent.telemetry import get_meter, get_tracer, init_telemetry, shutdown_telemetry

    _TELEMETRY_AVAILABLE = True
except ImportError:
    _TELEMETRY_AVAILABLE = False

# ============================================================================
# Exceptions
# ============================================================================


class AgentNotFoundError(Exception):
    """Raised when a task references an agent type with no approved definition."""


class AuthFailureDetectedError(Exception):
    """Raised when MCP auth failure is detected in a running session."""


class TaskCancelledByUserError(Exception):
    """Raised when a running session was interrupted by an explicit user cancel.

    Deliberately distinct from a provider/CancelledError: the dispatch loop must
    keep running after a user cancels one task, so this is caught at the task
    call site and converted into a normal ``cancelled`` outcome. Anything that
    was *not* an explicit user cancel keeps propagating as a real error.
    """

    def __init__(self, task_id: str | None = None) -> None:
        self.task_id = task_id
        super().__init__(
            f"Task {task_id} was cancelled by user request"
            if task_id
            else "Task was cancelled by user request"
        )


# ============================================================================
# Configuration
# ============================================================================

from lucent import settings as runtime_settings

MAX_CONCURRENT_SESSIONS = runtime_settings.daemon_max_sessions()
DAEMON_INTERVAL_MINUTES = runtime_settings.daemon_interval_minutes()
MODEL = runtime_settings.daemon_model_id() or ""
STALE_HEARTBEAT_MINUTES = runtime_settings.daemon_stale_heartbeat_minutes()

# Overall timeout for an entire run_session call (client start + create + response)
SESSION_TOTAL_TIMEOUT = runtime_settings.daemon_session_timeout_seconds()
# Idle timeout: kill session if no LLM activity for this long (seconds)
SESSION_IDLE_TIMEOUT = runtime_settings.daemon_session_idle_timeout_seconds()
# Watchdog: kill process if no log activity for this many seconds.
# CopilotClient can block the event loop, defeating asyncio timeouts.
# Default 3600s (1h) — must exceed the longest schedule interval to avoid
# killing the daemon during idle periods between cognitive cycles.
WATCHDOG_TIMEOUT = runtime_settings.daemon_watchdog_timeout_seconds()
WATCHDOG_CHECK_INTERVAL = 60
# How many cognitive cycles between autonomic maintenance runs
AUTONOMIC_INTERVAL = runtime_settings.daemon_autonomic_interval_cycles()
# How many cognitive cycles between learning extraction runs
LEARNING_INTERVAL = runtime_settings.daemon_learning_interval_cycles()
# Maximum characters stored from sub-agent results
MAX_RESULT_LENGTH = runtime_settings.daemon_max_result_length()

# ── Role-based loop configuration ─────────────────────────────────────────
# Each daemon instance can run a subset of roles. "all" is the always-on set:
# the controller supervises ephemeral per-org workers and the scheduler fires
# due work. The dispatcher role runs only inside the workers the controller
# spawns, so it is never implied by "all".
DAEMON_ROLES_STR = runtime_settings.daemon_roles()
# Set by the launcher on containers the controller spawns. A worker is a
# dispatcher for exactly one org and is the only process that idle-exits.
DAEMON_WORKER = os.environ.get("LUCENT_DAEMON_WORKER", "").strip().lower() in (
    "1",
    "true",
    "yes",
)
# Workers the controller keeps alive for an org even with nothing queued.
WORKER_MIN_WARM = runtime_settings.daemon_worker_min_warm()
# Seconds a worker above the warm floor stays alive with no work before exiting.
WORKER_IDLE_SECONDS = runtime_settings.daemon_worker_idle_seconds()
# Seconds between controller reconcile passes.
WORKER_RECONCILE_SECONDS = runtime_settings.daemon_worker_reconcile_seconds()
# Source reload is useful for local development but can interrupt durable work.
DAEMON_SOURCE_RELOAD_ENABLED = runtime_settings.daemon_source_reload_enabled()
# Dispatch loop: how often to poll if PG LISTEN misses a signal
DISPATCH_POLL_SECONDS = runtime_settings.daemon_dispatch_poll_seconds()
# Scheduler loop: how often to check for due schedules
SCHEDULER_CHECK_SECONDS = runtime_settings.daemon_scheduler_check_seconds()
# Time-based intervals for independent loops (derive defaults from cycle-count configs)
AUTONOMIC_MINUTES = runtime_settings.daemon_autonomic_minutes()
LEARNING_MINUTES = runtime_settings.daemon_learning_minutes()
# Memory vitality scoring: runs every 6 hours by default (360 minutes)
VITALITY_SCORING_MINUTES = runtime_settings.daemon_vitality_scoring_minutes()
# Shadow forgetting Candidate-A scoring: runs every 6 hours, offset +15m from vitality.
SHADOW_FORGET_SCORING_MINUTES = runtime_settings.daemon_shadow_forget_scoring_minutes()
SHADOW_FORGET_OFFSET_MINUTES = runtime_settings.daemon_shadow_forget_offset_minutes()
# Daily experience compression: runs once per day (default 1440 minutes = 24 hours)
COMPRESSION_MINUTES = runtime_settings.daemon_compression_minutes()

# Approval flow: when enabled, tasks go to needs-review before completing.
# When disabled, tasks complete immediately after successful execution.
REQUIRE_APPROVAL = runtime_settings.completion_human_approval_required()

# Request-level post-completion review configuration.
REQUEST_REVIEW_AGENT_TYPE = runtime_settings.request_review_agent_type()
REQUEST_REVIEW_FALLBACK_AGENT_TYPE = runtime_settings.request_review_fallback_agent_type()
REQUEST_REVIEW_MODEL = runtime_settings.request_review_model_id() or ""
REQUEST_REVIEW_TASK_TITLE = "Post-completion review"

_SANDBOX_TEMPLATE_OVERRIDE_KEYS = frozenset(
    {
        "repo_url",
        "branch",
        "timeout_seconds",
        "output_mode",
        "commit_approved",
        "reuse_within_request",
    }
)


def _apply_sandbox_template_overrides(
    template_config: dict, task_config: dict | None
) -> tuple[dict, set[str]]:
    """Merge persisted, allowlisted task overrides onto a fresh template."""
    overrides = (task_config or {}).get("_template_overrides")
    if not isinstance(overrides, dict):
        return dict(template_config), set()
    rejected = set(overrides) - _SANDBOX_TEMPLATE_OVERRIDE_KEYS
    return (
        {
            **template_config,
            **{
                key: value
                for key, value in overrides.items()
                if key in _SANDBOX_TEMPLATE_OVERRIDE_KEYS
            },
        },
        rejected,
    )


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    """Read a positive integer environment value with a safe fallback."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log(f"Invalid {name}={raw!r}; using default {default}", "WARN")
        return default
    return max(value, minimum)


# Context budgets are intentionally high. Modern daemon models can handle large
# review inputs, and premature truncation caused reviewers to miss missing
# durable artifacts. These limits are character budgets (roughly 4 chars/token)
# and should only cut content when approaching practical model/context limits.
TASK_CONTEXT_CHAR_BUDGET = _env_int("LUCENT_TASK_CONTEXT_CHAR_BUDGET", 180_000)
TASK_CONTEXT_ITEM_CHAR_BUDGET = _env_int("LUCENT_TASK_CONTEXT_ITEM_CHAR_BUDGET", 120_000)
REQUEST_REVIEW_CONTEXT_CHAR_BUDGET = _env_int(
    "LUCENT_REQUEST_REVIEW_CONTEXT_CHAR_BUDGET",
    360_000,
)
REQUEST_REVIEW_TASK_RESULT_CHAR_BUDGET = _env_int(
    "LUCENT_REQUEST_REVIEW_TASK_RESULT_CHAR_BUDGET",
    180_000,
)

# Decision pre-review gate budgets. The /v1/systemone state is re-sent per
# question, so the state budget doubles as an input-cost lever; 16k chars is
# far under the client-enforced 64 KiB body cap for ~21 questions.
DECISION_GATE_STATE_CHAR_BUDGET = _env_int("LUCENT_DECISION_GATE_STATE_CHAR_BUDGET", 16_000)
DECISION_GATE_TASK_RESULT_CHAR_BUDGET = _env_int(
    "LUCENT_DECISION_GATE_TASK_RESULT_CHAR_BUDGET",
    2_000,
)


def _truncate_for_context(text: str, limit: int, *, label: str = "content") -> str:
    """Trim text only when it exceeds a large context budget."""
    if len(text) <= limit:
        return text
    marker = (
        f"\n\n[... {label} truncated at {limit:,} characters because the "
        "aggregate prompt context is approaching the configured model budget ...]"
    )
    return text[: max(0, limit - len(marker))] + marker

# Git operations: daemon can commit (but never push without ALLOW_GIT_PUSH)
ALLOW_GIT_COMMIT = runtime_settings.daemon_git_commit_allowed()
ALLOW_GIT_PUSH = runtime_settings.daemon_git_push_allowed()

# Paths
DAEMON_DIR = Path(__file__).parent
COGNITIVE_PROMPT_PATH = DAEMON_DIR / "prompts" / "cognitive.md"


def _resolve_agent_def_path() -> Path:
    """Locate the daemon's cognitive agent definition.

    In a source checkout it sits beside the daemon package. In a container the
    package lives under site-packages, so the image ships the definitions at
    /app/.github — the same path the server's built-in sync looks for. Prefer
    whichever exists; fall back to the checkout path so a missing file degrades
    to the existing "no definition" behaviour rather than raising.
    """
    candidates = (
        Path("/app/.github/agents/lucent.agent.md"),
        DAEMON_DIR.parent / ".github" / "agents" / "lucent.agent.md",
    )
    return next((path for path in candidates if path.exists()), candidates[-1])


AGENT_DEF_PATH = _resolve_agent_def_path()
# MCP configuration — passed to all sessions
MCP_URL = runtime_settings.daemon_mcp_url()
MCP_API_KEY = runtime_settings.daemon_mcp_api_key()


def _refresh_config_from_runtime_settings() -> None:
    """Refresh daemon globals after DB-backed settings are loaded."""
    global MAX_CONCURRENT_SESSIONS, DAEMON_INTERVAL_MINUTES, MODEL
    global STALE_HEARTBEAT_MINUTES, SESSION_TOTAL_TIMEOUT, SESSION_IDLE_TIMEOUT
    global WATCHDOG_TIMEOUT, AUTONOMIC_INTERVAL, LEARNING_INTERVAL
    global MAX_RESULT_LENGTH, DAEMON_ROLES_STR, DAEMON_SOURCE_RELOAD_ENABLED
    global WORKER_MIN_WARM, WORKER_IDLE_SECONDS, WORKER_RECONCILE_SECONDS
    global DISPATCH_POLL_SECONDS
    global SCHEDULER_CHECK_SECONDS, AUTONOMIC_MINUTES, LEARNING_MINUTES
    global VITALITY_SCORING_MINUTES, SHADOW_FORGET_SCORING_MINUTES
    global SHADOW_FORGET_OFFSET_MINUTES, COMPRESSION_MINUTES
    global REQUIRE_APPROVAL
    global REQUEST_REVIEW_AGENT_TYPE, REQUEST_REVIEW_FALLBACK_AGENT_TYPE
    global REQUEST_REVIEW_MODEL, ALLOW_GIT_COMMIT, ALLOW_GIT_PUSH, MCP_URL

    MAX_CONCURRENT_SESSIONS = runtime_settings.daemon_max_sessions()
    DAEMON_INTERVAL_MINUTES = runtime_settings.daemon_interval_minutes()
    MODEL = runtime_settings.daemon_model_id() or ""
    STALE_HEARTBEAT_MINUTES = runtime_settings.daemon_stale_heartbeat_minutes()
    SESSION_TOTAL_TIMEOUT = runtime_settings.daemon_session_timeout_seconds()
    SESSION_IDLE_TIMEOUT = runtime_settings.daemon_session_idle_timeout_seconds()
    WATCHDOG_TIMEOUT = runtime_settings.daemon_watchdog_timeout_seconds()
    AUTONOMIC_INTERVAL = runtime_settings.daemon_autonomic_interval_cycles()
    LEARNING_INTERVAL = runtime_settings.daemon_learning_interval_cycles()
    MAX_RESULT_LENGTH = runtime_settings.daemon_max_result_length()
    DAEMON_ROLES_STR = runtime_settings.daemon_roles()
    DAEMON_SOURCE_RELOAD_ENABLED = runtime_settings.daemon_source_reload_enabled()
    WORKER_MIN_WARM = runtime_settings.daemon_worker_min_warm()
    WORKER_IDLE_SECONDS = runtime_settings.daemon_worker_idle_seconds()
    WORKER_RECONCILE_SECONDS = runtime_settings.daemon_worker_reconcile_seconds()
    DISPATCH_POLL_SECONDS = runtime_settings.daemon_dispatch_poll_seconds()
    SCHEDULER_CHECK_SECONDS = runtime_settings.daemon_scheduler_check_seconds()
    AUTONOMIC_MINUTES = runtime_settings.daemon_autonomic_minutes()
    LEARNING_MINUTES = runtime_settings.daemon_learning_minutes()
    VITALITY_SCORING_MINUTES = runtime_settings.daemon_vitality_scoring_minutes()
    SHADOW_FORGET_SCORING_MINUTES = runtime_settings.daemon_shadow_forget_scoring_minutes()
    SHADOW_FORGET_OFFSET_MINUTES = runtime_settings.daemon_shadow_forget_offset_minutes()
    COMPRESSION_MINUTES = runtime_settings.daemon_compression_minutes()
    REQUIRE_APPROVAL = runtime_settings.completion_human_approval_required()
    REQUEST_REVIEW_AGENT_TYPE = runtime_settings.request_review_agent_type()
    REQUEST_REVIEW_FALLBACK_AGENT_TYPE = runtime_settings.request_review_fallback_agent_type()
    REQUEST_REVIEW_MODEL = runtime_settings.request_review_model_id() or ""
    ALLOW_GIT_COMMIT = runtime_settings.daemon_git_commit_allowed()
    ALLOW_GIT_PUSH = runtime_settings.daemon_git_push_allowed()
    MCP_URL = runtime_settings.daemon_mcp_url()


def _resolve_default_model(preferred_model: str | None = None) -> str:
    """Resolve the current enabled default model from the model registry.

    Never invents a fallback model. If no enabled model exists,
    ``NoModelsAvailableError`` propagates so the daemon fails loudly instead of
    routing work to an arbitrary, possibly-unconfigured model.
    """
    return task_policy.resolve_default_model(preferred_model)


def _select_model_for_task(
    *,
    agent_type: str | None = None,
    title: str | None = None,
    description: str | None = None,
    explicit_model: str | None = None,
) -> tuple[str, str]:
    """Select a model for task execution without hardcoding model names."""
    return task_policy.select_model_for_task(
        agent_type=agent_type,
        title=title,
        description=description,
        explicit_model=explicit_model,
    )


class ModelAccessDeniedError(PermissionError):
    """Raised when daemon work would use a model unavailable to its owner."""


async def _accessible_models_for_user(
    user_id: str,
    org_id: str,
) -> list[Any]:
    """Return enabled, tool-capable models the task owner can use."""
    from lucent.db import ModelRepository, UserRepository, get_pool
    from lucent.db.models import get_authorized_models_pool
    from lucent.model_registry import list_models

    pool = await get_pool()
    user = await UserRepository(pool).get_by_id(user_id)
    if (
        not user
        or str(user.get("organization_id")) != str(org_id)
        or not user.get("is_active", False)
    ):
        raise ModelAccessDeniedError("Task owner is not an active user in this organization")

    # Usage is clearance-driven and default-deny: the daemon may only run a
    # model its owner was granted; a role grants nothing.
    model_pool = await get_authorized_models_pool(
        pool, {"id": str(user_id), "organization_id": str(org_id)}
    )
    accessible = await ModelRepository(model_pool).list_models_accessible_by(
        user_id,
        org_id,
        enabled_only=True,
        limit=500,
    )
    accessible_ids = {model["id"] for model in accessible["items"]}
    return [
        model
        for model in list_models()
        if model.id in accessible_ids and model.supports_tools
    ]


def _default_model_chain(
    *,
    explicit_model: str | None,
    accessible_models: list[Any],
    agent_type: str | None,
    title: str | None,
    description: str | None,
) -> tuple[str, str]:
    """The pre-auto selection chain, verbatim — the auto arbiter's fallback.

    Daemon-model short-circuit first, then :func:`select_model_for_task`.
    """
    from lucent.model_registry import select_model_for_task

    # An explicit task/request model always wins. The configured daemon model
    # is only a default for tasks that did not name one; otherwise a pinned
    # model (e.g. a request-level gemma pin) would be silently replaced by the
    # daemon's own chat model.
    if (
        not explicit_model
        and MODEL
        and any(model.id == MODEL for model in accessible_models)
    ):
        return MODEL, "configured daemon model is available to the task owner"
    selection = select_model_for_task(
        agent_type=agent_type,
        title=title,
        description=description,
        explicit_model=explicit_model,
        preferred_default=MODEL or None,
        models=accessible_models,
        require_tools=True,
    )
    return selection.model_id, selection.reason


async def _select_model_for_user(
    *,
    user_id: str,
    org_id: str,
    agent_type: str | None = None,
    title: str | None = None,
    description: str | None = None,
    explicit_model: str | None = None,
    use_auto: bool = True,
    selection_out: dict | None = None,
    task: dict | None = None,
) -> tuple[str, str]:
    """Select a tool-capable model strictly from the owner's ACL-visible catalog.

    With ``use_auto`` (the default), the flag-gated auto-selection arbiter
    engages when the task carries the ``model="auto"`` sentinel or names no
    model at all; the flag off (or any arbiter failure) falls back to
    :func:`_default_model_chain`, behaviorally identical to pre-auto
    dispatch. ``selection_out``, when given, receives a summary dict for the
    dispatch loop's ``model_auto_selected`` / ``model_auto_disabled`` events.
    """
    from lucent.llm.model_auto import is_auto_model

    # A task pinned to a coding-engine backend runs that backend's default model
    # when the task names none.
    if not explicit_model and task and task.get("backend_id"):
        try:
            from lucent.db import get_pool
            from lucent.llm.backend_selection import backend_default_model

            explicit_model = await backend_default_model(
                await get_pool(), str(task["backend_id"]), org_id=org_id
            )
        except Exception:
            explicit_model = None

    accessible_models = await _accessible_models_for_user(user_id, org_id)
    if not accessible_models:
        raise ModelAccessDeniedError("No enabled tool-capable model is available to this user")
    if explicit_model and not is_auto_model(explicit_model):
        if not any(model.id == explicit_model for model in accessible_models):
            raise ModelAccessDeniedError(
                f"Model '{explicit_model}' is not available to this user"
            )
    sentinel = is_auto_model(explicit_model)
    requested_model = explicit_model
    if sentinel:
        # The pseudo-id is not in any catalog: normalize to unset so the
        # fallback chain and later access checks see a concrete absence.
        explicit_model = None

    engage_auto = False
    if use_auto and (sentinel or not requested_model):
        try:
            from lucent import settings

            engage_auto = bool(
                settings.auto_selection_enabled(organization_id=org_id)
            )
        except Exception as flag_error:  # noqa: BLE001 — flag read fails open
            log(f"Auto-selection flag read failed: {flag_error}", "WARN")
            engage_auto = False

    if selection_out is not None:
        selection_out.update(
            {
                "trigger": (
                    "sentinel"
                    if sentinel
                    else ("unset_model" if not requested_model else "explicit")
                ),
                "engaged": engage_auto,
                "sentinel": sentinel,
            }
        )

    def _chain_pick() -> tuple[str, str]:
        return _default_model_chain(
            explicit_model=explicit_model,
            accessible_models=accessible_models,
            agent_type=agent_type,
            title=title,
            description=description,
        )

    if not engage_auto:
        if sentinel:
            log(
                "Auto model selection is disabled — resolving the \"auto\" "
                "sentinel via the default chain",
                "WARN",
            )
        return _chain_pick()

    try:
        choice = await model_auto.select_task_model(
            user_id=user_id,
            org_id=org_id,
            task=task or {},
            agent_type=agent_type,
            title=title,
            description=description,
            accessible_models=accessible_models,
            fallback_pick=_chain_pick,
        )
    except Exception as arbiter_error:  # noqa: BLE001 — the arbiter may never break dispatch
        picked, reason = _chain_pick()
        log(f"Auto-selection arbiter failed: {arbiter_error}; using the default chain", "WARN")
        if selection_out is not None:
            from lucent.llm.model_auto import AutoChoice

            selection_out["choice"] = AutoChoice(
                model_id=picked,
                source="fallback",
                reason=reason,
                fallback_reason=f"Auto-selection arbiter failed: {arbiter_error}",
            )
        return picked, reason
    if selection_out is not None:
        selection_out["choice"] = choice
    return choice.model_id, choice.reason


async def _assert_model_accessible_by_user(
    user_id: str,
    org_id: str,
    model_id: str,
) -> None:
    """Fail closed when a model grant changed after dispatch selection."""
    accessible_models = await _accessible_models_for_user(user_id, org_id)
    if not any(model.id == model_id for model in accessible_models):
        raise ModelAccessDeniedError(f"Model '{model_id}' is not available to this user")


def _task_requires_mcp_tool_usage(
    agent_type: str | None,
    title: str | None = None,
    description: str | None = None,
) -> bool:
    """Return True when a successful task must have used at least one MCP tool."""
    return task_policy.task_requires_mcp_tool_usage(agent_type, title, description)


def _required_task_tool_names(
    agent_type: str | None,
    title: str | None = None,
    description: str | None = None,
) -> set[str]:
    """Return specific tools a task must call to satisfy explicit instructions."""
    return task_policy.required_task_tool_names(agent_type, title, description)


def _missing_required_task_tools(
    required_tools: set[str],
    tool_counts: dict[str, int],
    *,
    has_durable_output: bool = False,
) -> list[str]:
    """Return required task tools that remain unsatisfied after a retry."""
    return task_policy.missing_required_task_tools(
        required_tools,
        tool_counts,
        has_durable_output=has_durable_output,
    )


def _task_skips_tool_validation(agent_type: str | None) -> bool:
    """Return True for task agents whose success must never depend on tool calls."""
    return task_policy.task_skips_tool_validation(agent_type)


def _build_missing_tool_continuation_prompt(
    *,
    description: str,
    prior_result: str,
    missing_tools: list[str],
    requires_operational_tool: bool,
) -> str:
    """Build a corrective continuation for a task that skipped required work."""
    if missing_tools:
        requirement = (
            "You must call these required tool(s) before responding: "
            f"{', '.join(missing_tools)}."
        )
    elif requires_operational_tool:
        requirement = "You must perform the required operational tool call before responding."
    else:
        requirement = "Complete any remaining required tool work before responding."

    return (
        "This response supersedes a prior attempt at the task below. Open by "
        "stating plainly that it supersedes that attempt and what was missed.\n\n"
        "Continue the task below. Your prior response is included for context; "
        "do not repeat its investigation unless needed to finish the work.\n\n"
        "The completion check found that required work was not performed. "
        f"{requirement}\n"
        "Do the missing work now using the available tools. Do not merely describe "
        "the intended tool call. Then provide a concise completion note.\n\n"
        "Tool-reporting rules:\n"
        "- Never state that a tool is unavailable, missing, not granted, or not "
        "permitted unless an actual invocation returned that error. If a call "
        "fails, quote the returned error text verbatim and name the tool.\n"
        "- Do not narrate tool access when a call succeeds — call it and report "
        "the outcome.\n"
        "- If a required tool is listed and you have it, call it. Do not explain "
        "in prose why you cannot; attempt the call and report what happened.\n\n"
        f"Original task:\n{description}\n\n"
        f"Prior response:\n{prior_result[:10000]}"
    )

# Database URL for direct key provisioning.
# Prefers DAEMON_DATABASE_URL (restricted lucent_daemon role) over DATABASE_URL
# (full-privilege server role). The restricted role can only manage api_keys.
def _resolve_daemon_database_url() -> str:
    """Resolve daemon DB URL from environment.

    Resolution order:
    1. DAEMON_DATABASE_URL (preferred — uses least-privilege lucent_daemon role)
    2. DATABASE_URL (full-privilege, used by the server)
    3. Local dev fallback (matches docker-compose defaults, personal mode only)
    """
    daemon_url = os.environ.get("DAEMON_DATABASE_URL")
    if daemon_url:
        return daemon_url

    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        return database_url

    mode = os.environ.get("LUCENT_MODE", "personal").lower()
    if mode == "team":
        raise RuntimeError(
            "DAEMON_DATABASE_URL or DATABASE_URL must be set in team mode."
        )

    # Local dev fallback — matches docker-compose.yml defaults.
    # Override with LUCENT_DEV_DATABASE_URL if your local password differs.
    dev_password = os.environ.get("POSTGRES_PASSWORD", "change-me-insecure-dev-password")
    dev_port = os.environ.get("LUCENT_DB_PORT", "5433")
    fallback = os.environ.get(
        "LUCENT_DEV_DATABASE_URL",
        f"postgresql://lucent:{dev_password}@localhost:{dev_port}/lucent",
    )
    sys.stderr.write(
        "WARNING: Neither DAEMON_DATABASE_URL nor DATABASE_URL is set. "
        "Using local dev fallback. Set DAEMON_DATABASE_URL in production.\n"
    )
    return fallback


DATABASE_URL = _resolve_daemon_database_url()

# The hidden system org is secrets-only and is never a daemon target.
SYSTEM_ORG_NAME = "__lucent_system__"

# A daemon is single-tenant: it operates on exactly one organization. The bound
# org is resolved once and cached. Operators can pin it explicitly with
# LUCENT_DAEMON_ORG (org id or name); otherwise the daemon auto-binds to the
# single real org (the "just works" local / docker-compose case) and refuses to
# guess when multiple real orgs exist.
DAEMON_ORG = os.environ.get("LUCENT_DAEMON_ORG", "").strip()
_resolved_daemon_org: tuple[str, str] | None = None  # (org_id, org_name)


async def _resolve_daemon_org(conn) -> tuple[str, str] | None:
    """Resolve the single organization this daemon operates on.

    Returns (org_id, org_name), or None if it cannot be determined yet.
    Never selects the hidden system org. Resolution order:

    1. LUCENT_DAEMON_ORG — explicit operator binding (matched by id or name).
    2. The single real org, if exactly one exists (auto-bind, local default).
    3. Otherwise None — zero real orgs (nothing to do yet) or multiple real
       orgs with no explicit binding (ambiguous; refuse and tell the operator).
    """
    return await organization.resolve_daemon_org(conn)


async def _resolve_service_org(conn) -> tuple[str, str] | None:
    """The org whose service identity this process acts under (see helper)."""
    return await organization.resolve_service_org(conn)


async def _org_name(conn, organization_id: str) -> str | None:
    """Display name for one org (identity labelling, never authority)."""
    try:
        row = await DaemonRepository(conn).resolve_organization(organization_id)
        return str(row["name"]) if row else None
    except Exception:
        return None


async def _list_daemon_orgs(conn) -> list[tuple[str, str]]:
    """Every real organization this daemon may serve, as (id, name).

    The controller is multi-org by design: it supervises work for all of them
    and spawns a correctly-bound worker per org. This is the roster it needs to
    do that, and the fallback identity source when no single-tenant binding
    applies.
    """
    return await organization.list_daemon_orgs(conn)


async def _ensure_daemon_service_user(conn, org_id: str) -> dict | None:
    """Get (or self-heal) the org-scoped daemon-service user for ``org_id``.

    Real orgs get this user at creation time (OrganizationRepository.create).
    For orgs created before that change, the daemon provisions it on first run
    using its users INSERT grant. Direct SQL avoids the app-layer side effect of
    creating an individual memory for a system account.
    """
    return await organization.ensure_daemon_service_user(conn, org_id)


# Key expiry — daemon keys auto-expire and are refreshed each cycle
KEY_TTL_HOURS = 24
PROACTIVE_KEY_ROTATION_MINUTES = 60

# Daemon API key scopes — currently broad ("read" + "write" = full access).
# TODO(security): Narrow to daemon-specific scopes once MCP tool-level scope
# enforcement is implemented. See security audit finding M3.
DAEMON_KEY_SCOPES = ["read", "write"]

# These are set dynamically after key provisioning in LucentDaemon.start()
#
# One credential per organization. A daemon API key is scoped to a single org,
# and every tenant call must carry the key of the org it acts for — so a
# multi-org controller holds a *set* of org-scoped keys and never one credential
# that spans tenants. ``API_HEADERS``/``MCP_CONFIG`` remain the credential of
# the process's own service org, which is exactly what a single-tenant worker
# uses for everything.
MCP_CONFIG: dict = {}
API_BASE = MCP_URL.replace("/mcp", "/api")
API_HEADERS: dict = {"Content-Type": "application/json"}
#: org_id -> headers carrying that org's own daemon key.
API_HEADERS_BY_ORG: dict[str, dict] = {}
#: org_id -> MCP config for that org's own key.
MCP_CONFIG_BY_ORG: dict[str, dict] = {}


def api_headers_for(organization_id: str | None) -> dict:
    """Headers for a call acting on behalf of one organization.

    Falls back to the process credential only when no org-scoped key exists —
    which for a controller means one org could reach another's data, so callers
    that know their org must always pass it.
    """
    if organization_id:
        scoped = API_HEADERS_BY_ORG.get(str(organization_id))
        if scoped is not None:
            return scoped
    return API_HEADERS


def mcp_config_for(organization_id: str | None) -> dict:
    if organization_id:
        scoped = MCP_CONFIG_BY_ORG.get(str(organization_id))
        if scoped is not None:
            return scoped
    return MCP_CONFIG


def _build_auth_config(api_key: str) -> tuple[dict, dict]:
    """Build MCP_CONFIG and API_HEADERS from a valid API key."""
    return key_verification.build_auth_config(api_key)


# ============================================================================
# API Key Provisioning
# ============================================================================

#: org_id -> plaintext daemon key for that org (never shared across orgs).
_KEY_BY_ORG: dict[str, str] = {}
# Tracks the current key's DB id so we can revoke it on shutdown
_current_key_db_id: str | None = None
# Tracks the current key expiry for proactive rotation checks
_current_key_expires_at: datetime | None = None
# Lock to prevent concurrent key provisioning from multiple async loops
_key_provision_lock: asyncio.Lock | None = None


def _get_key_lock() -> asyncio.Lock:
    """Get or create the key provisioning lock (must be called from event loop)."""
    global _key_provision_lock
    if _key_provision_lock is None:
        _key_provision_lock = asyncio.Lock()
    return _key_provision_lock


async def _provision_daemon_api_key(
    instance_id: str, organization_id: str | None = None
) -> str | None:
    """Provision an instance-scoped API key with a 24-hour expiry.

    Uses the restricted lucent_daemon DB role which can manage api_keys and
    has SELECT on users/organizations plus INSERT on users for self-heal. The
    key is scoped to the daemon-service user of the single org this daemon is
    bound to (see _resolve_daemon_org) — never the hidden system org.

    Returns the plain-text hs_ key, or None on failure.
    """
    return await daemon_keys.provision_daemon_api_key(
        instance_id, organization_id=organization_id or ""
    )


async def _revoke_current_key() -> None:
    """Revoke every org key this process provisioned (called on shutdown)."""
    await daemon_keys.revoke_all_keys()


async def _mint_scoped_api_key(
    *,
    memory_scope: str,  # 'user' or 'org_shared_only'
    memory_scope_user_id: str | None = None,
    org_id: str,
    ttl_minutes: int = 60,
) -> str | None:
    """Mint a temporary API key constrained to one memory scope."""
    return await scoped_keys.mint_scoped_api_key(
        memory_scope=memory_scope,
        memory_scope_user_id=memory_scope_user_id,
        org_id=org_id,
        ttl_minutes=ttl_minutes,
    )


def _build_scoped_memory_server_config(
    *,
    scoped_key: str,
    memory_scope: str,
    org_id: str,
    memory_scope_user_id: str | None = None,
    tools: list[str],
    extra_headers: dict[str, str] | None = None,
) -> dict:
    """Build a task-scoped internal memory-server configuration."""
    return scoped_keys.build_scoped_memory_server_config(
        scoped_key=scoped_key,
        memory_scope=memory_scope,
        org_id=org_id,
        memory_scope_user_id=memory_scope_user_id,
        tools=tools,
        extra_headers=extra_headers,
    )


# Managed-tool carrier: the scoped memory-server MCP config is where granted
# managed tools are injected at dispatch time (the definition-runtime tool
# names below). If the carrier never materializes — e.g. MCP_CONFIG was wiped
# so the scoped-server block is skipped — every granted tool is silently
# missing from the composed surface.
_MANAGED_TOOL_RUNTIME_TOOLS = (
    "list_tool_definitions",
    "get_tool_definition",
    "run_managed_tool",
)


def compose_task_tool_surface(
    *,
    carrier_tools: list[str] | None,
    managed_tool_names: list[str | None],
) -> dict:
    """Derive the task's composed MCP surface for dispatch-time telemetry.

    Returns the composed tool count, ``run_managed_tool`` presence, and the
    resolved granted tool names. Pure function of the task's MCP config and
    its managed-tool grants, so both the telemetry payload and the fail-fast
    refusal can be derived and tested without a live server.
    """
    tools = [t for t in (carrier_tools or []) if isinstance(t, str)]
    granted = [name for name in managed_tool_names if name]
    return {
        "composed_tool_count": len(tools),
        "run_managed_tool": "run_managed_tool" in tools,
        "granted_tool_names": granted,
    }


async def _refresh_scoped_memory_server_config(
    mcp_config: dict | None,
) -> dict | None:
    """Refresh a scoped task key without widening its data access."""
    return await scoped_keys.refresh_scoped_memory_server_config(mcp_config)


# Schedule titles that require org-shared-only processing.
# Technical memory consolidation is retired; model-backed schedules now default
# to per-user memory scope unless a future org-wide maintenance task is added.
_ORG_SHARED_SCHEDULE_TITLES = frozenset()


def _get_required_memory_scope(task_title: str, request_title: str) -> str | None:
    """Return an OVERRIDE memory scope for special system tasks.

    Returns:
                - 'org_shared_only' for org-wide maintenance schedules that have no
                    single owning user and must operate only on shared org memories.
        - None for everything else, which means the dispatcher will use its
          default of 'user' scoped to the request's owning user. This is the
          security floor: every user-initiated task runs under the user's
          ACL. There is no opt-out — including auto-created post-completion
          review tasks, which previously bypassed scoping and incorrectly
          ran with daemon-wide org access.
    """
    # Check the request title (schedule-generated requests use [Scheduled] prefix)
    clean_title = request_title.replace("[Scheduled] ", "")

    if clean_title in _ORG_SHARED_SCHEDULE_TITLES:
        return "org_shared_only"
    # 'user' scope is the dispatcher's default; per-user schedules don't
    # need to be enumerated here anymore.
    return None


async def _verify_api_key(api_key: str) -> bool:
    """Whether the daemon may keep using ``api_key``.

    True unless the server *definitively* rejects the key (HTTP 401/403). An
    indeterminate probe result (timeout, transport error, 5xx) also returns
    True: the key is kept rather than re-provisioned. The probe targets the
    dedicated lightweight /api/auth/verify endpoint (an indexed api_keys
    lookup, available in all modes unlike /api/users/me), so a slow/failed
    probe is a transport problem, never an auth verdict — treating it as an
    auth rejection is what produced the ~60s re-provisioning loop.
    """
    return not await key_verification.is_api_key_rejected(api_key)


def _get_key_time_remaining() -> timedelta | None:
    """Return remaining lifetime for the current daemon key, if known."""
    return key_verification.get_key_time_remaining(_current_key_expires_at)


def _should_rotate_proactively() -> bool:
    """Return True when the current key is close enough to expiry to rotate."""
    return key_verification.should_rotate_proactively(
        _current_key_expires_at,
        proactive_rotation_minutes=PROACTIVE_KEY_ROTATION_MINUTES,
    )


async def _served_org_ids() -> list[str]:
    """Organizations this process must hold credentials for.

    A worker serves exactly the org the launcher pinned it to. A controller
    serves every org with work, so it needs one credential per org — the entire
    point of the split is that no single credential spans them.
    """
    import asyncpg

    if DAEMON_WORKER and DAEMON_ORG:
        resolved = await _resolve_daemon_org_conn()
        return [resolved[0]] if resolved else []
    conn = None
    try:
        conn = await asyncpg.connect(DATABASE_URL)
        orgs = await _list_daemon_orgs(conn)
        return [org_id for org_id, _name in orgs]
    except Exception as error:
        log(f"Could not enumerate organizations for key provisioning: {error}", "WARN")
        return []
    finally:
        if conn is not None:
            await conn.close()


async def _resolve_daemon_org_conn():
    import asyncpg

    conn = None
    try:
        conn = await asyncpg.connect(DATABASE_URL)
        return await _resolve_daemon_org(conn)
    except Exception as error:
        log(f"Org resolution failed: {error}", "WARN")
        return None
    finally:
        if conn is not None:
            await conn.close()


async def ensure_valid_api_key(instance_id: str = "local") -> str:
    """Ensure this process holds a valid daemon key for every org it serves.

    One key per organization, never one key across organizations. A daemon key
    is org-scoped server-side, so holding a single credential while acting for
    several orgs would mean every call after the first runs as the wrong tenant.

    Returns the credential for the process's own service org (the single org for
    a worker), which callers that have no org context use.
    """
    global MCP_API_KEY, MCP_CONFIG, API_HEADERS

    # One-time cleanup: remove legacy key file if it exists
    _key_file = Path(__file__).parent / ".daemon_api_key"
    if _key_file.exists():
        try:
            _key_file.unlink()
            log("Removed legacy .daemon_api_key file")
        except Exception:
            pass

    org_ids = await _served_org_ids()
    if not org_ids:
        log("WARNING: No organization to provision a daemon API key for", "WARN")
        MCP_API_KEY = ""
        MCP_CONFIG, API_HEADERS = _build_auth_config("")
        return ""

    primary_org = None
    for org_id in org_ids:
        key = await _key_for_org(instance_id, org_id)
        if key is None:
            continue
        if primary_org is None:
            primary_org = org_id

    if primary_org is None:
        log("WARNING: Could not provision a daemon service API key", "WARN")
        MCP_API_KEY = ""
        MCP_CONFIG, API_HEADERS = _build_auth_config("")
        return ""

    # Process-level credential = the service org's own key.
    own = API_HEADERS_BY_ORG.get(primary_org)
    MCP_CONFIG = MCP_CONFIG_BY_ORG.get(primary_org, {})
    API_HEADERS = own or {"Content-Type": "application/json"}
    MCP_API_KEY = _KEY_BY_ORG.get(primary_org, "")
    log(
        f"Daemon holds {len(API_HEADERS_BY_ORG)} org-scoped credential(s); "
        f"process identity is org {primary_org[:8]}"
    )
    return MCP_API_KEY


async def _key_for_org(instance_id: str, organization_id: str) -> str | None:
    """Ensure one org has a valid, non-expired daemon key; return it.

    Reuse is per org: a key provisioned for org A is never handed to org B.
    """
    existing = _KEY_BY_ORG.get(organization_id)
    if existing and daemon_keys.recorded_key_id(organization_id):
        if await _verify_api_key(existing):
            remaining = key_verification.get_key_time_remaining(
                daemon_keys.recorded_key_expiry(organization_id)
            )
            if not key_verification.should_rotate_proactively(
                daemon_keys.recorded_key_expiry(organization_id),
                proactive_rotation_minutes=PROACTIVE_KEY_ROTATION_MINUTES,
            ):
                return existing
            log(
                f"Daemon key for org {organization_id[:8]} is near expiry "
                f"({max(0, int((remaining or timedelta()).total_seconds() // 60))}m) "
                "— rotating proactively"
            )

    new_key = await _provision_daemon_api_key(instance_id, organization_id)
    if not new_key:
        return None
    _KEY_BY_ORG[organization_id] = new_key
    mcp, headers = _build_auth_config(new_key)
    API_HEADERS_BY_ORG[organization_id] = headers
    MCP_CONFIG_BY_ORG[organization_id] = mcp
    log(f"Daemon API key provisioned for org {organization_id[:8]}")
    return new_key


async def _handle_auth_failure(
    instance_id: str,
    *,
    force_rotate: bool = False,
    organization_id: str | None = None,
) -> bool:
    """Re-provision the key of the org whose call just failed authentication.

    Rotation is per org. Rotating every credential because one org's key was
    rejected would churn unrelated orgs' keys and briefly break their workers
    too; and a failure observed on an org-scoped call says nothing about the
    others.
    """
    global MCP_API_KEY, MCP_CONFIG, API_HEADERS, _current_key_db_id, _current_key_expires_at

    lock = _get_key_lock()
    async with lock:
        org_id = organization_id
        if org_id is None:
            resolved = await _resolve_service_org_conn()
            org_id = resolved[0] if resolved else None
        if org_id is None:
            log(
                "Auth failure with no organization to rotate a key for",
                "ERROR",
            )
            return False

        existing = _KEY_BY_ORG.get(org_id)
        if (
            not force_rotate
            and daemon_keys.recorded_key_id(org_id)
            and existing
            and await _verify_api_key(existing)
        ):
            return True

        if force_rotate:
            remaining = key_verification.get_key_time_remaining(
                daemon_keys.recorded_key_expiry(org_id)
            )
            log(
                f"Daemon key for org {org_id[:8]} near expiry — proactively "
                f"rotating ({max(0, int((remaining or timedelta()).total_seconds() // 60))}m remaining)"
            )
        else:
            log(
                f"Auth failure detected for org {org_id[:8]} — "
                "re-provisioning that org's key...",
                "WARN",
            )

        _KEY_BY_ORG.pop(org_id, None)
        API_HEADERS_BY_ORG.pop(org_id, None)
        MCP_CONFIG_BY_ORG.pop(org_id, None)

        new_key = await _provision_daemon_api_key(instance_id, org_id)
        if not new_key:
            log(
                f"Failed to re-provision daemon API key for org {org_id[:8]}",
                "ERROR",
            )
            return False

        _KEY_BY_ORG[org_id] = new_key
        mcp, headers = _build_auth_config(new_key)
        API_HEADERS_BY_ORG[org_id] = headers
        MCP_CONFIG_BY_ORG[org_id] = mcp
        # Keep the process-level credential in step when this org IS the
        # process's service org. Otherwise the process credential belongs to a
        # different org and must not be overwritten with this one's key.
        service = await _resolve_service_org_conn()
        if service and service[0] == org_id:
            MCP_API_KEY = new_key
            MCP_CONFIG, API_HEADERS = mcp, headers
        _current_key_db_id = daemon_keys.recorded_key_id(org_id)
        _current_key_expires_at = daemon_keys.recorded_key_expiry(org_id)
        log(f"Re-provisioned daemon API key for org {org_id[:8]}")
        return True


async def _resolve_service_org_conn():
    import asyncpg

    conn = None
    try:
        conn = await asyncpg.connect(DATABASE_URL)
        return await _resolve_service_org(conn)
    except Exception as error:
        log(f"Service-org resolution failed: {error}", "WARN")
        return None
    finally:
        if conn is not None:
            await conn.close()


async def _verify_and_provision_key(
    instance_id: str, *, organization_id: str | None = None
) -> bool:
    """Validate this process's daemon key (or one org's) and rotate if needed.

    ``organization_id`` narrows the check to a single tenant's credential. A
    worker always passes its org; the controller passes the org whose call
    failed so only that credential is rotated.
    """
    if organization_id is not None:
        key = _KEY_BY_ORG.get(organization_id)
        if key and await _verify_api_key(key):
            if key_verification.should_rotate_proactively(
                daemon_keys.recorded_key_expiry(organization_id),
                proactive_rotation_minutes=PROACTIVE_KEY_ROTATION_MINUTES,
            ):
                return await _handle_auth_failure(
                    instance_id, force_rotate=True, organization_id=organization_id
                )
            return True
        return await _handle_auth_failure(instance_id, organization_id=organization_id)

    if _current_key_db_id and MCP_API_KEY and await _verify_api_key(MCP_API_KEY):
        if _should_rotate_proactively():
            return await _handle_auth_failure(instance_id, force_rotate=True)
        return True
    return await _handle_auth_failure(instance_id)


# ============================================================================
# Direct API Client (no LLM needed)
# ============================================================================


class RequestAPI(InstanceAPI, TaskAPI):
    """REST API client for the request tracking system."""

    API_TIMEOUT = 15

    @staticmethod
    async def list_active_work() -> dict | None:
        """Fetch all non-completed requests with task status summaries."""
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(f"{API_BASE}/requests/active", headers=API_HEADERS)
                if resp.status_code == 200:
                    return resp.json()
        except Exception as e:
            log(f"API list_active_work failed: {e}", "WARN")
        return None

    @staticmethod
    async def list_planning_targets(
        api_key: str | None = None,
    ) -> list[dict] | None:
        """Fetch goal milestones the planner MUST progress this cycle.

        When ``api_key`` is provided (typically a user-scoped key minted
        for per-user fan-out), the request is authenticated with that key
        and the server-side handler scopes the result to that user's
        goals automatically.
        """
        try:
            headers = (
                {"Authorization": f"Bearer {api_key}"}
                if api_key else API_HEADERS
            )
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(
                    f"{API_BASE}/requests/planning-targets",
                    headers=headers,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    return payload.get("targets") or []
                log(
                    f"planning-targets returned HTTP {resp.status_code}: "
                    f"{resp.text[:200]}",
                    "WARN",
                )
        except Exception as e:
            log(f"API list_planning_targets failed: {e}", "WARN")
        return None

    @staticmethod
    async def list_recently_completed() -> list[dict]:
        """Fetch requests completed in the last 2 hours for dedup."""
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(
                    f"{API_BASE}/requests/recently-completed",
                    headers=API_HEADERS,
                    params={"hours": 2},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("items", [])
        except Exception as e:
            log(f"API list_recently_completed failed: {e}", "WARN")
        return []

    @staticmethod
    async def get_request_memories(request_id: str) -> list[dict]:
        """Fetch linked memories for a request."""
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(
                    f"{API_BASE}/requests/{request_id}/memories",
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("items", [])
                else:
                    log(f"API get_request_memories returned {resp.status_code}: {resp.text[:200]}", "WARN")
        except Exception as e:
            log(f"API get_request_memories failed: {e}", "WARN")
        return []

    @staticmethod
    async def list_requests(status: str | None = None) -> dict | None:
        params = {}
        if status:
            params["status"] = status
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(
                    f"{API_BASE}/requests",
                    params=params if params else None,
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    return resp.json()
        except Exception as e:
            log(f"API list_requests failed: {e}", "WARN")
        return None

    @staticmethod
    async def list_requests_in_review() -> list[dict]:
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(f"{API_BASE}/requests/review", headers=API_HEADERS)
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("items", data) if isinstance(data, dict) else data
        except Exception as e:
            log(f"API list_requests_in_review failed: {e}", "WARN")
        return []

    @staticmethod
    async def create_request(
        title: str,
        description: str | None = None,
        source: str = "cognitive",
        backend_id: str | None = None,
        requested_model: str | None = None,
    ) -> dict | None:
        body = {"title": title, "source": source}
        if description:
            body["description"] = description
        if backend_id:
            body["backend_id"] = backend_id
        if requested_model:
            body["requested_model"] = requested_model
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.post(f"{API_BASE}/requests", json=body, headers=API_HEADERS)
                if resp.status_code in (200, 201):
                    return resp.json()
        except Exception as e:
            log(f"API create_request failed: {e}", "WARN")
        return None

    @staticmethod
    async def create_task(
        request_id: str,
        title: str,
        agent_type: str | None = None,
        description: str | None = None,
        sequence_order: int = 0,
        model: str | None = None,
        reasoning_effort: str | None = None,
        requesting_user_id: str | None = None,
        output_contract: dict | None = None,
        backend_id: str | None = None,
    ) -> dict | None:
        body = {"title": title, "sequence_order": sequence_order}
        if agent_type:
            body["agent_type"] = agent_type
        if description:
            body["description"] = description
        if model:
            body["model"] = model
        if backend_id:
            body["backend_id"] = backend_id
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
        if requesting_user_id:
            body["requesting_user_id"] = requesting_user_id
        if output_contract:
            body["output_contract"] = output_contract
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.post(
                    f"{API_BASE}/requests/{request_id}/tasks", json=body, headers=API_HEADERS
                )
                if resp.status_code in (200, 201):
                    return resp.json()
                log(
                    f"API create_task returned {resp.status_code}: {resp.text[:300]}",
                    "WARN",
                )
        except Exception as e:
            log(f"API create_task failed: {e}", "WARN")
        return None

    @staticmethod
    async def update_request_status(request_id: str, status: str) -> dict | None:
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.patch(
                    f"{API_BASE}/requests/{request_id}/status",
                    json={"status": status},
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    return resp.json()
                log(
                    f"API update_request_status returned {resp.status_code}: {resp.text[:200]}",
                    "WARN",
                )
        except Exception as e:
            log(f"API update_request_status failed: {e}", "WARN")
        return None

    @staticmethod
    async def retry_task(task_id: str) -> dict | None:
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.post(
                    f"{API_BASE}/requests/tasks/{task_id}/retry",
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    return resp.json()
                log(f"API retry_task returned {resp.status_code}: {resp.text[:200]}", "WARN")
        except Exception as e:
            log(f"API retry_task failed: {e}", "WARN")
        return None

    @staticmethod
    async def get_request_context(request_id: str) -> tuple[str, str]:
        """Fetch parent request description and completed sibling task results.

        Returns (request_description, sibling_results_text).
        """
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(
                    f"{API_BASE}/requests/{request_id}", headers=API_HEADERS
                )
                if resp.status_code != 200:
                    return "", ""
                data = resp.json()
        except Exception as e:
            log(f"API get_request_context failed: {e}", "WARN")
            return "", ""

        request_desc = data.get("description", "")
        target_repo = data.get("target_repo") or ""
        target_paths = data.get("target_paths") or []
        if target_repo or target_paths:
            request_desc = (
                f"{request_desc}\n\n"
                "--- TARGET PERSISTENCE SCOPE ---\n"
                f"target_repo: {target_repo or 'unspecified'}\n"
                f"target_paths: {target_paths or []}\n"
                "Repo-backed deliverables must be persisted as concrete file changes "
                "and reported with paths plus commit/URL."
            ).strip()
        review_feedback = (data.get("review_feedback") or "").strip()
        if review_feedback:
            request_desc = (
                f"{request_desc}\n\n"
                "--- REVIEW FEEDBACK (REWORK REQUIRED) ---\n"
                f"{review_feedback}\n"
                "This feedback is mandatory context for retried/rework tasks."
            ).strip()
        tasks = data.get("tasks", [])

        # Collect results from completed sibling tasks. Do not aggressively
        # summarize here: downstream and review agents often need the full
        # artifact body to verify consistency and persistence. Only truncate
        # when the aggregate context approaches the configured model budget.
        sibling_parts = []
        total_len = 0
        max_context = TASK_CONTEXT_CHAR_BUDGET

        for t in tasks:
            if t.get("status") != "completed":
                continue

            parts = [
                (
                    f"## Task: {t.get('title', 'Untitled')} (completed)\n"
                    f"Model: {t.get('model', 'default')} | Agent: {t.get('agent_type', '?')}"
                )
            ]

            # Structured contract path (preferred): pass validated JSON output for reliable
            # inter-task transfer, with summary text for compact context.
            result_structured = t.get("result_structured")
            validation_status = t.get("validation_status", "not_applicable")
            if result_structured and validation_status in ("valid", "repair_succeeded"):
                structured_json = json.dumps(result_structured, indent=2)
                structured_json = _truncate_for_context(
                    structured_json,
                    TASK_CONTEXT_ITEM_CHAR_BUDGET,
                    label="structured output",
                )
                parts.append(f"\n### Structured Output\n```json\n{structured_json}\n```")
                summary = t.get("result_summary")
                if summary:
                    parts.append(f"\n### Summary\n{summary}")
            else:
                # Backward-compatible text fallback for legacy tasks or failed validation.
                result_text = t.get("result") or ""
                if not result_text:
                    continue
                result_text = _truncate_for_context(
                    result_text,
                    TASK_CONTEXT_ITEM_CHAR_BUDGET,
                    label="task result",
                )
                parts.append(f"\n{result_text}")

            sibling_text = "\n".join(parts)
            if total_len + len(sibling_text) > max_context:
                remaining = max_context - total_len
                if remaining > 10_000:
                    sibling_parts.append(
                        _truncate_for_context(
                            sibling_text,
                            remaining,
                            label="completed sibling task results",
                        )
                    )
                sibling_parts.append(
                    "[Additional completed task results omitted because the "
                    f"aggregate context exceeded {max_context:,} characters. "
                    "Use get_request_details/search/full artifacts if needed.]"
                )
                break
            sibling_parts.append(sibling_text)
            total_len += len(sibling_text)

        sibling_text = "\n\n".join(sibling_parts) if sibling_parts else ""
        return request_desc, sibling_text

    @staticmethod
    async def get_request(request_id: str) -> dict | None:
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(f"{API_BASE}/requests/{request_id}", headers=API_HEADERS)
                if resp.status_code == 200:
                    return resp.json()
        except Exception as e:
            log(f"API get_request failed: {e}", "WARN")
        return None

    @staticmethod
    async def get_user_role(user_id: str, org_id: str) -> str | None:
        """Look up user role via the API (consistent with other RequestAPI methods)."""
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.get(
                    f"{API_BASE}/users/{user_id}",
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if str(data.get("organization_id", "")) == org_id:
                        return data.get("role", "member")
                return None
        except Exception as e:
            log(f"Failed to resolve user role for dispatch: {e}", "WARN")
            return None

    @staticmethod
    async def release_stale(stale_minutes: int = 30) -> int:
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.post(
                    f"{API_BASE}/requests/queue/release-stale",
                    params={"stale_minutes": stale_minutes},
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    return resp.json().get("released", 0)
        except Exception as e:
            log(f"API release_stale failed: {e}", "WARN")
        return 0

    @staticmethod
    async def reconcile_statuses() -> int:
        """Reconcile request statuses that got out of sync with task states."""
        try:
            async with httpx.AsyncClient(timeout=RequestAPI.API_TIMEOUT) as client:
                resp = await client.post(
                    f"{API_BASE}/requests/queue/reconcile",
                    headers=API_HEADERS,
                )
                if resp.status_code == 200:
                    return resp.json().get("reconciled", 0)
        except Exception as e:
            log(f"API reconcile_statuses failed: {e}", "WARN")
        return 0


# ============================================================================
# Logging
# ============================================================================


def _is_writable_directory(directory: Path) -> bool:
    """Whether a log file can actually be created in ``directory``."""
    import tempfile

    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".lucent-probe-"):
            return True
    except Exception:
        return False


def _resolve_log_file() -> str:
    """Pick where to write the daemon log, or "" to disable file logging.

    A repo checkout writes next to the daemon source, matching the documented
    ``nohup ... >> daemon/daemon.log`` pattern. When the daemon runs from an
    installed wheel that directory is inside ``site-packages`` — not writable by
    the runtime user, and the wrong place for a log regardless — so fall back to
    the working directory, and then to no file at all (stderr only).
    """
    for directory in (DAEMON_DIR, Path.cwd()):
        if _is_writable_directory(directory):
            return str(directory / "daemon.log")
    return ""


def _configure_daemon_logging():
    """Configure structured logging for the daemon process."""
    os.environ.setdefault("LUCENT_LOG_FORMAT", "human")
    log_file = _resolve_log_file()
    os.environ.setdefault("LUCENT_LOG_FILE", log_file)
    if log_file:
        # The daemon is typically launched with stderr redirected to LOG_FILE
        # (e.g. `nohup python -m daemon.daemon >> daemon/daemon.log 2>&1`).
        # Without this, every log line would be written twice to the file:
        # once by the rotating file handler, and again when the stderr handler
        # flushes to the redirected fd. Any real Python crash/traceback that
        # bypasses the logger still reaches the file through the stderr
        # redirection.
        os.environ.setdefault("LUCENT_LOG_STDERR", "false")
    else:
        # Nowhere to write a file (e.g. an installed wheel in a container):
        # keep logging to stderr so output is not silently discarded.
        os.environ.setdefault("LUCENT_LOG_STDERR", "true")
    os.environ.setdefault("LUCENT_LOG_FILE_MAX_BYTES", "10485760")  # 10 MB
    os.environ.setdefault("LUCENT_LOG_FILE_BACKUP_COUNT", "5")

    # Add src to path so lucent package is importable
    src_dir = str(DAEMON_DIR.parent / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    from lucent.logging import configure_logging, get_logger

    configure_logging()
    return get_logger(__name__)


# Lazy-initialized logger — set up in main() after arg parsing
_logger = None

# Monotonic timestamp of last log() call — used by the watchdog thread
_last_activity = time.monotonic()
_last_activity_lock = threading.Lock()


def _touch_activity():
    """Update the last-activity timestamp (called from log())."""
    global _last_activity
    with _last_activity_lock:
        _last_activity = time.monotonic()


def _watchdog_loop():
    """Watchdog thread: kill the process if no log activity for WATCHDOG_TIMEOUT seconds.

    Runs as a daemon thread. This exists because CopilotClient can block the
    asyncio event loop with synchronous IO, defeating asyncio.wait_for() timeouts.
    A separate OS thread is the only reliable way to detect this.
    """
    while True:
        time.sleep(WATCHDOG_CHECK_INTERVAL)
        with _last_activity_lock:
            idle = time.monotonic() - _last_activity
        if idle > WATCHDOG_TIMEOUT:
            # Use stderr since logging may itself be blocked
            sys.stderr.write(
                f"[WATCHDOG] No activity for {idle:.0f}s (limit {WATCHDOG_TIMEOUT}s). "
                f"Killing process.\n"
            )
            sys.stderr.flush()
            os._exit(1)


def log(
    message: str,
    level: str = "INFO",
    *,
    request_id: str | None = None,
    user_id: str | None = None,
):
    """Log via the structured logging module.

    Optional request_id/user_id values are pushed into log contextvars for this
    log call so JSONFormatter/HumanFormatter can include them automatically.
    """
    _touch_activity()
    restore_context = False
    prev_request_id: str | None = None
    prev_user_id: str | None = None

    if request_id is not None or user_id is not None:
        try:
            from lucent.log_context import (
                get_request_id,
                get_user_id,
                set_request_id,
                set_user_id,
            )

            prev_request_id = get_request_id()
            prev_user_id = get_user_id()
            if request_id is not None:
                set_request_id(request_id)
            if user_id is not None:
                set_user_id(user_id)
            restore_context = True
        except Exception:
            restore_context = False

    if _logger is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"[{timestamp}] [{level}] {message}\n")
        if restore_context:
            try:
                from lucent.log_context import set_request_id, set_user_id

                set_request_id(prev_request_id)
                set_user_id(prev_user_id)
            except Exception:
                pass
        return

    try:
        from lucent.logging import STREAM, THOUGHT

        level_map = {
            "INFO": _logger.info,
            "WARN": _logger.warning,
            "WARNING": _logger.warning,
            "ERROR": _logger.error,
            "STREAM": lambda msg: _logger.log(STREAM, msg),
            "THOUGHT": lambda msg: _logger.log(THOUGHT, msg),
            "DEBUG": _logger.debug,
        }
        log_fn = level_map.get(level.upper(), _logger.info)
        log_fn(message)
    finally:
        if restore_context:
            try:
                from lucent.log_context import set_request_id, set_user_id

                set_request_id(prev_request_id)
                set_user_id(prev_user_id)
            except Exception:
                pass


# ============================================================================
# System Message Builders
# ============================================================================


async def build_cognitive_prompt() -> str:
    """Build the system message for the cognitive loop session."""
    return await _build_cognitive_prompt(
        cognitive_prompt_path=COGNITIVE_PROMPT_PATH,
        agent_definition_path=AGENT_DEF_PATH,
        list_active_work=RequestAPI.list_active_work,
        list_recently_completed=RequestAPI.list_recently_completed,
        list_requests=RequestAPI.list_requests,
    )


async def load_instance_agent(agent_type: str) -> dict | None:
    """Load an instance agent definition from the database, if one exists."""
    return await definition_loading.load_instance_agent(agent_type)


async def load_accessible_agent(
    *,
    org_id: str,
    requester_user_id: str,
    agent_type: str,
    agent_definition_id: str | None = None,
) -> dict | None:
    """Load an active agent definition accessible to the requesting user."""
    return await definition_loading.load_accessible_agent(
        org_id=org_id,
        requester_user_id=requester_user_id,
        agent_type=agent_type,
        agent_definition_id=agent_definition_id,
    )


async def load_accessible_skills_for_agent(
    *, org_id: str, requester_user_id: str, agent_id: str
) -> list[dict]:
    """Load active skills granted to an agent and accessible to requester."""
    return await definition_loading.load_accessible_skills_for_agent(
        org_id=org_id, requester_user_id=requester_user_id, agent_id=agent_id
    )


async def load_accessible_mcp_servers_for_agent(
    *, org_id: str, requester_user_id: str, agent_id: str
) -> list[dict]:
    """Load active MCP servers granted to an agent and accessible to requester."""
    return await definition_loading.load_accessible_mcp_servers_for_agent(
        org_id=org_id, requester_user_id=requester_user_id, agent_id=agent_id
    )


async def load_accessible_hooks_for_agent(
    *, org_id: str, requester_user_id: str, agent_id: str
) -> list[dict]:
    """Load active hooks granted to an agent and accessible to requester."""
    return await definition_loading.load_accessible_hooks_for_agent(
        org_id=org_id, requester_user_id=requester_user_id, agent_id=agent_id
    )


async def load_accessible_managed_tools_for_agent(
    *, org_id: str, requester_user_id: str, agent_id: str
) -> list[dict]:
    """Load active managed tools granted to an agent and accessible to requester."""
    return await definition_loading.load_accessible_managed_tools_for_agent(
        org_id=org_id, requester_user_id=requester_user_id, agent_id=agent_id
    )


async def load_instance_skills_for_agent(agent_id: str) -> list[dict]:
    """Load skills granted to an instance agent."""
    return await definition_loading.load_instance_skills_for_agent(agent_id)


def resolve_env_vars(value: str) -> str:
    """Resolve ${ENV_VAR} patterns in a string from environment variables."""
    return runtime_environment.resolve_env_vars(value)


async def resolve_runtime_value(value: str) -> str:
    """Resolve env interpolation and optional secret:// runtime references."""
    return await runtime_environment.resolve_runtime_value(value)


async def get_secret_provider():
    """Get the configured secret provider, initializing lazily when needed."""
    return await runtime_environment.get_secret_provider()


async def build_subagent_prompt(
    agent_type: str,
    task_description: str,
    task_context: str = "",
    agent_definition_id: str | None = None,
    resolved_agent: dict | None = None,
    resolved_skills: list[dict] | None = None,
    resolved_tools: list[dict] | None = None,
    active_user_context: str = "",
) -> str:
    """Build the system message for a sub-agent session."""
    return await _build_subagent_prompt(
        agent_type,
        task_description,
        task_context,
        agent_definition_id,
        resolved_agent,
        resolved_skills,
        resolved_tools,
        active_user_context,
    )


async def _load_request_owner_context(user_id: str, org_id: str) -> str:
    """Load prompt context for an exact request owner without widening scope."""
    user: dict[str, Any] = {"id": user_id, "organization_id": org_id}
    individual_memory = None
    try:
        conn = await connect_scoped(DATABASE_URL, organization_id=org_id, user_id=user_id)
        try:
            user_row, memory_row = await DaemonRepository(
                conn
            ).get_request_owner_context(user_id=user_id, organization_id=org_id)
            if user_row:
                user = dict(user_row)
            individual_memory = memory_row
        finally:
            await conn.close()
    except Exception:
        log(f"Failed to load request owner context for user {user_id[:8]}", "WARN")
    return render_active_user_context(user, individual_memory)


# ============================================================================
# Daemon
# ============================================================================


class LucentDaemon(
    RuntimeLoopsMixin,
    SupervisorMixin,
    WorkerLifecycleMixin,
    CognitiveCycleMixin,
    RuntimeConfigurationMixin,
    SchedulingMixin,
    TaskValidationMixin,
    DecompositionHelpersMixin,
    AutonomicMixin,
    RequestReviewMixin,
    SandboxLifecycleMixin,
):
    """Orchestrates Lucent's cognitive architecture.

        Runs three core loops:
      - dispatcher:  event-driven task execution (PG LISTEN + polling)
      - scheduler:   checks and fires due schedules (including system schedules
                     for cognitive planning, memory maintenance, and learning)
            - decomposition: immediately turns new requests into tasks
    """

    # "all" is the always-on set: the controller supervises ephemeral per-org
    # workers, the scheduler fires due work. The dispatcher runs only inside the
    # workers the controller spawns, so it is explicit-only and never implied by
    # "all" — a process with the dispatcher role is a worker (or a deliberately
    # hand-run in-process dispatcher).
    ALL_ROLES = frozenset({"scheduler", "controller"})
    DISPATCHER_ROLE = "dispatcher"
    CONTROLLER_ROLE = "controller"
    SCHEDULER_ROLE = "scheduler"

    def __init__(self):
        self.active_sessions: list = []
        self._claim_operations = 0
        self._session_terminal_outcomes: dict[str, dict[str, str | bool | None]] = {}
        self.running = False
        self.draining = False  # True = stop new work, wait for in-flight sessions
        self._shutdown_started = False  # idempotence guard for shutdown signals
        self.cycle_count = 0
        # Whether built-in system schedules have been seeded for the bound org.
        # Starts False; set once seeding succeeds (may defer on brand-new
        # instances until an organization exists — the scheduler loop retries).
        self._schedules_seeded = False
        # Worker idle-exit clock: last time this process was doing work. Only
        # read by an on-demand worker; unused (and never advanced) otherwise.
        self._last_work_at = time.monotonic()
        # Controller state: the launcher is built lazily on first reconcile.
        self._launcher = None
        # Unique instance ID for distributed coordination
        hostname = platform.node() or "unknown"
        self.instance_id = f"{hostname}-{os.getpid()}-{int(datetime.now(timezone.utc).timestamp())}"

        # Role-based loop configuration
        self.roles = self._resolve_roles(DAEMON_ROLES_STR)

        # PG LISTEN infrastructure for event-driven dispatch
        self._listen_conn = None
        self._listen_lock = asyncio.Lock()
        self._task_ready = asyncio.Event()
        self._request_ready = asyncio.Event()
        self._decomposition_ready = asyncio.Event()
        self._decomposition_request_ids: set[str] = set()

        # Hard-cancel coordination. A user cancel arrives as a 'task_cancel'
        # notification; it must stop exactly one provider session and must never
        # escape into the dispatch loop. These maps let a cancel target the
        # right asyncio task, and _cancelled_sessions records *why* a session
        # ended so run_session can distinguish a requested interrupt from a
        # genuine provider failure.
        self._active_task_sessions: dict[str, str] = {}
        self._active_session_tasks: dict[str, asyncio.Task] = {}
        self._cancelled_sessions: set[str] = set()

        # Live runtime-settings refresh: re-read DB-backed settings so admin
        # changes take effect without a daemon restart. Throttled to avoid
        # hammering the DB on every dispatch poll.
        self._settings_reload_lock = asyncio.Lock()
        self._settings_reloaded_at = 0.0

        # MCP memory-tool usage tracking per session (for observability)
        self._session_mcp_trackers: dict[str, list[dict]] = {}
        self._session_tool_trackers: dict[str, list[dict]] = {}
        # Per-session token-usage accumulator (input/output), incremented in
        # record_stream_usage; fusion dispatch pops its candidate/session
        # keys to build the fusion_completed telemetry totals.
        self._session_usage_totals: dict[str, dict[str, int]] = {}

        # OTEL instrumentation — create tracer and metrics (no-ops when unavailable)
        self._init_telemetry_instruments()

    def _init_telemetry_instruments(self):
        """Create OTEL tracer and metric instruments.

        All instruments are no-ops when telemetry is unavailable or disabled.
        """
        if not _TELEMETRY_AVAILABLE:
            self._tracer = None
            self._meter = None
            return

        self._tracer = get_tracer("lucent.daemon")
        self._meter = get_meter("lucent.daemon")

        # Gauges / UpDownCounters
        self._sessions_active = self._meter.create_up_down_counter(
            "daemon.sessions.active",
            description="Number of currently active LLM sessions",
        )
        self._drain_active = self._meter.create_up_down_counter(
            "daemon.drain.active",
            description="1 when daemon is draining for restart, 0 otherwise",
        )

        # Counters
        self._sessions_total = self._meter.create_counter(
            "daemon.sessions.total",
            description="Total sessions run by status (success/error/timeout)",
        )
        self._cognitive_cycles_total = self._meter.create_counter(
            "daemon.cognitive_cycles.total",
            description="Total cognitive cycles executed",
        )
        self._tasks_dispatched_total = self._meter.create_counter(
            "daemon.tasks.dispatched.total",
            description="Total tasks dispatched by agent_type",
        )
        self._tasks_completed_total = self._meter.create_counter(
            "daemon.tasks.completed.total",
            description="Total tasks completed by status (success/failed)",
        )

        # Histograms
        self._session_duration = self._meter.create_histogram(
            "daemon.session.duration_seconds",
            description="Duration of LLM sessions in seconds",
            unit="s",
        )

    @staticmethod
    def _parse_roles(roles_str: str) -> set[str]:
        """Parse role configuration into a set of enabled roles.

        ``all`` expands to ALL_ROLES only. The dispatcher is accepted when named
        explicitly but is never implied by ``all``, so the always-on process
        supervises rather than dispatching unless an operator opts in.
        """
        known = LucentDaemon.ALL_ROLES | {LucentDaemon.DISPATCHER_ROLE}
        roles = {r.strip().lower() for r in roles_str.split(",") if r.strip()}
        unknown = roles - known - {"all"}
        if unknown:
            log(f"Unknown daemon roles ignored: {unknown}", "WARN")
        selected = (roles - {"all"}) & known
        if "all" in roles:
            selected |= set(LucentDaemon.ALL_ROLES)
        return selected

    def _resolve_roles(self, roles_str: str) -> set[str]:
        """Parse the configured roles for this process."""
        return self._parse_roles(roles_str)

    async def _task_matches_bound_org(self, claimed: dict) -> bool:
        """Confirm a freshly claimed task belongs to this daemon's bound org.

        The claim query is already org-scoped server-side, so this is defense in
        depth. It matters most for ephemeral workers, whose org binding was
        injected by the controller rather than resolved locally: a worker must
        never run a session for an org it was not bound to. On mismatch the task
        is released so the right worker can pick it up, and the caller must not
        start a session.
        """
        task_org = str(claimed.get("organization_id") or "")
        if not task_org:
            # Nothing to compare; the server-side org scope stands on its own.
            return True
        bound = await self._get_daemon_org_id()
        if bound and task_org != str(bound):
            log(
                f"Refusing task {str(claimed.get('id', ''))[:8]}: org "
                f"{task_org[:8]} does not match bound org {str(bound)[:8]}",
                "ERROR",
            )
            await RequestAPI.release_task(str(claimed["id"]), self.instance_id)
            return False
        return True

    async def start(self):
        """Start the daemon."""
        log("Lucent daemon starting...")
        self.running = True

        # Initialize OTEL telemetry (no-op if unavailable or OTEL_ENABLED=false)
        if _TELEMETRY_AVAILABLE:
            init_telemetry(service_name="lucent-daemon")

        # Initialize the lucent DB pool so that subsystems using `get_pool()`
        # (sandbox manager, repo access service, memory access service, etc.)
        # can operate. The daemon also has its own direct asyncpg connections
        # for polling, but shared services use the pool.
        try:
            from lucent.db.pool import init_db as _init_db
            # The daemon uses DAEMON_DATABASE_URL (or falls back to DATABASE_URL).
            # Pass explicitly so init_db uses the same connection the daemon does.
            # run_migrations=False: the daemon connects with the least-privilege
            # lucent_daemon role which intentionally lacks DDL (CREATE on schema
            # public). Migrations are the server's responsibility — attempting them
            # here fails with "permission denied for schema public" and aborts pool
            # init, which would silently strand runtime settings, the model registry,
            # and role parsing on hardcoded defaults.
            _pool = await _init_db(database_url=DATABASE_URL, run_migrations=False)
            # Boot tenant context: post-cutover the pool connects as the
            # RLS-bound lucent_daemon role, and the startup reads below run
            # before any org context exists. Bind the daemon session role
            # (the org-wide branch every migration-116 policy carries) and
            # clear it before the daemon's polling/loop paths start so no
            # background task inherits boot context through ContextVar copy.
            # The boot reads target exempt tables (runtime_settings, models);
            # the org GUC is bound only when the operator binding is already
            # a UUID — a name would make policy ::uuid casts error instead
            # of failing closed, and boot reads need no org GUC at all.
            from uuid import UUID as _UUID

            from lucent.db.pool import clear_tenant_scope, set_tenant_scope

            _boot_org = DAEMON_ORG or None
            if _boot_org:
                try:
                    _UUID(_boot_org)
                except ValueError:
                    _boot_org = None
            set_tenant_scope(organization_id=_boot_org, role="daemon")
            try:
                try:
                    from lucent.settings import load_runtime_settings_from_db

                    await load_runtime_settings_from_db(_pool)
                    _refresh_config_from_runtime_settings()
                    self.roles = self._resolve_roles(DAEMON_ROLES_STR)
                except Exception as settings_exc:
                    log(f"Failed to load runtime settings from DB: {settings_exc}", "WARN")
                try:
                    from lucent.model_registry import load_models_from_db

                    await load_models_from_db(_pool)
                except Exception as model_exc:
                    log(f"Failed to load model registry from DB: {model_exc}", "WARN")
            finally:
                clear_tenant_scope()
            log("Lucent DB pool initialized")
        except Exception as e:
            log(f"Failed to initialize Lucent DB pool: {e}", "WARN")

        # Initialize the secret provider so org-scoped model-provider
        # credentials (e.g. the Copilot github_token) can be resolved during
        # LLM sessions. The API server does this at startup; the daemon runs its
        # own LLM sessions, so it must too. Without it SecretRegistry stays empty
        # and the Copilot engine silently falls back to no credentials, failing
        # with "Session was not created with authentication info or custom
        # provider" on container daemons whose Copilot CLI is not logged in.
        try:
            from lucent.db import get_pool as _get_secret_pool

            _secret_pool = await _get_secret_pool()
            await initialize_secret_provider(_secret_pool)
            log("Secret provider initialized")
        except Exception as secret_exc:
            log(f"Failed to initialize secret provider: {secret_exc}", "WARN")

        # Ensure we have a valid API key for EVERY org we serve, before
        # anything else. One key per org: no credential spans tenants.
        await ensure_valid_api_key(self.instance_id)
        for org_id in await self._scheduled_org_ids():
            await RequestAPI.register_instance(
                self.instance_id,
                hostname=platform.node(),
                pid=os.getpid(),
                roles=sorted(self.roles),
                metadata={
                    "model": _resolve_default_model(),
                    "max_sessions": MAX_CONCURRENT_SESSIONS,
                },
                organization_id=org_id,
            )

        # Start the watchdog thread — detects event loop freezes
        watchdog = threading.Thread(target=_watchdog_loop, daemon=True, name="watchdog")
        watchdog.start()
        log(f"Watchdog started (timeout={WATCHDOG_TIMEOUT}s, check={WATCHDOG_CHECK_INTERVAL}s)")

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._handle_shutdown)

        # Report the engine that the resolved default model actually routes to
        # (per-model routing), not the global default — they can differ.
        _default_model = _resolve_default_model()
        if _LLM_ENGINE_AVAILABLE:
            try:
                engine_name = get_engine_for_model(_default_model).name
            except Exception:
                engine_name = get_engine_name()
        else:
            engine_name = "copilot-direct"
        log(
            f"Daemon ready. Instance: {self.instance_id}, "
            f"Roles: {','.join(sorted(self.roles))}, "
            f"Engine: {engine_name} (multi-engine routing enabled), "
            f"Model: {_default_model}, Max sessions: {MAX_CONCURRENT_SESSIONS}"
        )

        # Populate LLM engine model registry from DB (for Ollama/custom providers)
        if _LLM_ENGINE_AVAILABLE:
            try:
                from lucent.llm.langchain_engine import register_model
                async with httpx.AsyncClient(timeout=15) as _c:
                    _resp = await _c.get(f"{API_BASE}/admin/models", headers=API_HEADERS)
                resp = _resp.json() if _resp.status_code == 200 else None
                if resp and resp.get("items"):
                    registered = 0
                    for m in resp["items"]:
                        engine = m.get("engine")
                        if m.get("provider") not in ("anthropic", "openai", "google") or engine:
                            register_model(
                                m["id"],
                                m["provider"],
                                m.get("api_model_id", ""),
                                engine=engine,
                            )
                            registered += 1
                    if registered:
                        log(f"Registered {registered} model override(s) in LLM engine")
            except Exception as e:
                log(f"Model registry sync skipped: {e}", "WARN")

        # Recover from stale state on startup (workflow-audit/phase-4):
        # release stuck tasks and fix request statuses that drifted while we were down.
        try:
            stale = await RequestAPI.release_stale(STALE_HEARTBEAT_MINUTES)
            reconciled = await RequestAPI.reconcile_statuses()
            if stale or reconciled:
                log(f"Startup recovery: released {stale} stale tasks, reconciled {reconciled} requests")
        except Exception as e:
            log(f"Startup recovery failed (non-fatal): {e}", "WARN")

        # Reconcile the sandboxes table against the containers that actually
        # exist, then keep reconciling on the idle sweep. Stale rows are closed
        # at zero duration so they can never bill phantom hours, abandoned
        # containers are recorded and destroyed, and the confirmed-live set is
        # refreshed. The two processes (API and daemon) serialise through an
        # advisory lock, so whichever boots first wins this startup round.
        try:
            from lucent.sandbox.manager import get_sandbox_manager

            _sandbox_manager = get_sandbox_manager()
            _reconcile_result = await _sandbox_manager.reconcile()
            _sandbox_manager.start_background_sweep()
            if _reconcile_result.closed_count or _reconcile_result.orphan_count:
                log(
                    f"Sandbox reconciliation: {_reconcile_result.summary()}",
                    "WARN",
                )
            elif not _reconcile_result.ok:
                log(
                    "Sandbox reconciliation skipped: "
                    f"{_reconcile_result.skipped_reason}",
                    "WARN",
                )
        except Exception as e:
            log(f"Sandbox startup reconciliation failed (non-fatal): {e}", "WARN")

        # Seed system schedules — built-in schedules that drive autonomous work.
        # On a brand-new instance no real organization may exist yet (the user
        # hasn't signed up). Seeding then defers; the scheduler loop retries it
        # so schedules appear as soon as the org is created — no restart needed.
        self._schedules_seeded = await self._seed_system_schedules()

    async def _seed_system_schedules(self):
        """Ensure built-in system schedules exist for this organization.

        System schedules replace the old autonomic and cognitive loops.
        They can be modified (interval, enabled) but not deleted.
        Idempotent — creates missing schedules and refreshes existing built-in
        schedule definitions from the on-disk source constants while preserving
        runtime state such as enabled/next_run_at.
        Uses direct DB connection (same pattern as key provisioning).
        """
        # Local import: module imports asyncpg only under TYPE_CHECKING, and
        # this path used to crash at runtime with "name 'asyncpg' is not
        # defined" — seeding silently never replaced missing schedules.
        import asyncpg

        try:
            conn = await asyncpg.connect(DATABASE_URL)
            try:
                # System schedules belong to the service identity's org, which
                # for a multi-org controller is a chosen identity rather than a
                # tenant restriction.
                bound = await _resolve_service_org(conn)
                if bound:
                    await DaemonRepository(conn).set_daemon_scope(bound[0])
                if not bound:
                    log(
                        "Cannot seed system schedules — no organization exists yet "
                        "(will retry once an organization is created)",
                        "WARN",
                    )
                    return False
                org_id, _org_name = bound

                user = await _ensure_daemon_service_user(conn, org_id)
                if not user:
                    log("Cannot seed system schedules — no daemon-service user", "WARN")
                    return False


                user_id = str(user["id"])

                await DaemonRepository(
                    conn
                ).disable_memory_consolidation_schedule(org_id)

                system_schedules = [
                    {
                        "title": "Cognitive Planning",
                        "description": (
                            "Autonomous planning cycle — perceive state, reason about priorities, "
                            "create requests and tasks to drive work forward. Short-circuits "
                            "with schedule.skipped when cheap state probes find no actionable "
                            "planning signals."
                        ),
                        "agent_type": "lucent",
                        "schedule_type": "interval",
                        "interval_seconds": DAEMON_INTERVAL_MINUTES * 60,
                        "prompt": self._build_cognitive_schedule_prompt(),
                    },
                    {
                        "title": "Learning Extraction",
                        "description": (
                            "Process recent work results and feedback into small, focused "
                            "technical memories, or update the relevant skill, agent, or tool. "
                            "Prefer several precise memories over one broad one: memories are "
                            "retrieved by semantic similarity, so a narrow memory about one "
                            "system retrieves better than a large merged one. Record durable "
                            "facts only — never a report of the run itself. Short-circuits "
                            "with schedule.skipped when there are no unextracted recent "
                            "result or feedback memories."
                        ),
                        "agent_type": "reflection",
                        "schedule_type": "interval",
                        "interval_seconds": LEARNING_MINUTES * 60,
                        "prompt": LEARNING_EXTRACTION_PROMPT,
                    },
                    {
                        "title": "Experience Compression",
                        "description": (
                            "Daily compression of granular experience memories into concise daily digests. "
                            "Short-circuits with schedule.skipped when there are no eligible "
                            "experience memories before today."
                        ),
                        "agent_type": "memory",
                        "schedule_type": "cron",
                        "cron_expression": "0 4 * * *",
                        "prompt": EXPERIENCE_COMPRESSION_PROMPT,
                    },
                    {
                        "title": "Shadow Forget Scoring",
                        "description": (
                            "Run Candidate-A graph-centrality pruning as shadow-only scoring. "
                            "Writes sidecar rows and emits comparison metrics only. Short-circuits "
                            "with schedule.skipped when shadow forgetting is disabled or no "
                            "memories need fresh sidecar scores."
                        ),
                        "agent_type": "memory",
                        "schedule_type": "interval",
                        "interval_seconds": SHADOW_FORGET_SCORING_MINUTES * 60,
                        "startup_offset_seconds": SHADOW_FORGET_OFFSET_MINUTES * 60,
                        "prompt": SHADOW_FORGET_SCORING_PROMPT,
                    },
                ]

                created = 0
                updated = 0
                for sched in system_schedules:
                    workflow_action = {
                        "action_type": "task",
                        "title": sched["title"],
                        "description": sched["prompt"],
                        "agent_type": sched["agent_type"],
                        "sequence_order": 0,
                    }
                    trigger_config = {
                        "schedule_type": sched["schedule_type"],
                        "timezone": "UTC",
                    }
                    if sched["title"] == "Cognitive Planning":
                        # Structured goal/milestone deduplication makes each
                        # planning pass idempotent, so prior schedule wrapper
                        # requests must not suppress the next cycle.
                        trigger_config["allow_concurrent"] = True
                    if sched.get("interval_seconds"):
                        trigger_config["interval_seconds"] = sched["interval_seconds"]
                    if sched.get("cron_expression"):
                        trigger_config["cron_expression"] = sched["cron_expression"]
                    request_template = {
                        "title_prefix": "[Scheduled]",
                        "title": sched["title"],
                        "description": sched["description"],
                        "dependency_policy": "strict",
                    }
                    review_instructions = (
                        "Review the generated request and recorded task outputs "
                        "before approval."
                    )
                    existing = await DaemonRepository(conn).find_system_schedule(
                        org_id,
                        sched["title"],
                    )
                    if existing:
                        # Built-in system schedule definitions are source-controlled.
                        # Refresh definition fields on startup so prompt fixes take
                        # effect, but preserve operational state (enabled, status,
                        # next_run_at, run history).
                        await DaemonRepository(conn).update_system_schedule(
                            str(existing["id"]),
                            org_id,
                            {
                                "description": sched["description"],
                                "agent_type": sched["agent_type"],
                                "schedule_type": sched["schedule_type"],
                                "interval_seconds": sched.get("interval_seconds"),
                                "cron_expression": sched.get("cron_expression"),
                                "prompt": sched["prompt"],
                                "trigger_config": trigger_config,
                                "request_template": request_template,
                                "actions": [workflow_action],
                                "review_instructions": review_instructions,
                            },
                        )
                        updated += 1
                        continue

                    now = datetime.now(timezone.utc)
                    interval_seconds = sched.get("interval_seconds")
                    cron_expression = sched.get("cron_expression")
                    startup_offset_seconds = int(sched.get("startup_offset_seconds", 0) or 0)
                    if sched["schedule_type"] == "interval" and interval_seconds:
                        next_run_at = now + timedelta(
                            seconds=interval_seconds + startup_offset_seconds
                        )
                    else:
                        next_run_at = now + timedelta(minutes=5)  # first cron run in 5 min

                    await DaemonRepository(conn).create_system_schedule(
                        {
                            "title": sched["title"],
                            "organization_id": org_id,
                            "description": sched["description"],
                            "agent_type": sched["agent_type"],
                            "schedule_type": sched["schedule_type"],
                            "interval_seconds": interval_seconds,
                            "cron_expression": cron_expression,
                            "next_run_at": next_run_at,
                            "prompt": sched["prompt"],
                            "created_by": user_id,
                            "trigger_config": trigger_config,
                            "request_template": request_template,
                            "actions": [workflow_action],
                            "review_instructions": review_instructions,
                        },
                    )
                    created += 1

                if created:
                    log(f"Seeded {created} system schedule(s)")
                if updated:
                    log(f"Refreshed {updated} existing system schedule definition(s)")
                if not created and not updated:
                    log("System schedules verified (all exist)")
                return True

            finally:
                await conn.close()

        except Exception as e:
            log(f"System schedule seeding failed (non-fatal): {e}", "WARN")
            return False

    async def _list_active_goal_users(self, org_id: str) -> list[dict[str, Any]]:
        """Return users that need a cognitive planning iteration this cycle.

        A user qualifies if they have at least one truly-active goal memory OR
        at least one request awaiting feedback-loop processing (status
        'rejection_processing'). Users with rejected requests but no active
        goals must still be iterated so the planner can consume the rejection
        feedback and close the loop — otherwise rejected requests remain in
        rejection_processing forever.
        """
        try:
            conn = await connect_scoped(DATABASE_URL, organization_id=org_id)
        except Exception as e:
            log(f"Cognitive fan-out DB connect failed: {e}", "WARN")
            return []

        try:
            return await DaemonRepository(conn).list_active_goal_users(org_id)
        except Exception as e:
            log(f"Cognitive fan-out query failed: {e}", "WARN")
            return []
        finally:
            await conn.close()

    async def _list_memory_maintenance_users(
        self,
        org_id: str,
        schedule_title: str,
    ) -> list[dict[str, Any]]:
        """Return memory owners with work for a per-user maintenance pass."""
        try:
            conn = await connect_scoped(DATABASE_URL, organization_id=org_id)
        except Exception as e:
            log(f"{schedule_title} fan-out DB connect failed: {e}", "WARN")
            return []

        repository = DaemonRepository(conn)
        try:
            if schedule_title == "Experience Compression":
                return await repository.list_experience_compression_users(org_id)
            if schedule_title == "Learning Extraction":
                return await repository.list_learning_extraction_users(org_id)
            return []
        except Exception as e:
            log(f"{schedule_title} fan-out query failed: {e}", "WARN")
            return []
        finally:
            await conn.close()

    async def _run_memory_maintenance_fanout(
        self,
        *,
        task_id: str,
        request_id: str,
        org_id: str,
        schedule_title: str,
        agent_type: str,
        system_message: str,
        description: str,
        model: str,
        reasoning_effort: str | None,
        mcp_config_base: dict[str, Any],
        enable_config_discovery: bool,
        hooks: list[dict] | None,
        agent_definition_id: str,
        skill_names: list[str],
    ) -> str:
        """Run a maintenance schedule separately under every eligible owner's scope."""
        users = await self._list_memory_maintenance_users(org_id, schedule_title)
        if not users:
            return f"{schedule_title} fan-out: no eligible memory owners."

        summaries: list[str] = []
        for user_row in users:
            user_id = str(user_row.get("user_id") or "").strip()
            if not user_id:
                continue
            try:
                scoped_key = await _mint_scoped_api_key(
                    memory_scope=MEMORY_SCOPE_USER,
                    memory_scope_user_id=user_id,
                    org_id=org_id,
                    ttl_minutes=60,
                )
                if not scoped_key:
                    raise RuntimeError("scoped key minting failed")

                scoped_mcp = dict(mcp_config_base)
                scoped_mcp["memory-server"] = _build_scoped_memory_server_config(
                    scoped_key=scoped_key,
                    memory_scope=MEMORY_SCOPE_USER,
                    org_id=org_id,
                    memory_scope_user_id=user_id,
                    tools=["*"],
                    extra_headers={
                        "X-Lucent-Agent-Definition-Id": agent_definition_id,
                        "X-Lucent-Task-Id": task_id,
                        "X-Lucent-Request-Id": request_id,
                    },
                )
                user_model, _model_reason = await _select_model_for_user(
                    user_id=user_id,
                    org_id=org_id,
                    agent_type=agent_type,
                    title=schedule_title,
                    description=description,
                    use_auto=False,  # internal hygiene pass — keep the cheap chain
                )
                result = await self.run_session(
                    f"{schedule_title.lower().replace(' ', '-')}-{user_id[:8]}",
                    system_message,
                    (
                        f"Execute this {schedule_title} pass for the scoped user only. "
                        "You can access only that user's memories; do not attempt to "
                        "discover or modify memories owned by anyone else.\n\n"
                        f"{description}"
                    ),
                    model=user_model,
                    reasoning_effort=reasoning_effort,
                    mcp_config_override=scoped_mcp,
                    enable_config_discovery=enable_config_discovery,
                    hooks=hooks,
                    audit_context={
                        "source": "daemon.memory_maintenance_fanout",
                        "organization_id": org_id,
                        "user_id": user_id,
                        "request_id": request_id,
                        "task_id": task_id,
                        "agent_definition_id": agent_definition_id,
                        "agent_type": agent_type,
                        "skill_names": skill_names,
                        "model": model,
                        "reasoning_effort": reasoning_effort,
                    },
                )
                summaries.append(f"user={user_id[:8]} status={'completed' if result is not None else 'empty'}")
            except Exception as e:
                log(f"{schedule_title} fan-out failed for user {user_id[:8]}: {e}", "WARN")
                summaries.append(f"user={user_id[:8]} status=error")

        return f"{schedule_title} fan-out complete: " + "; ".join(summaries)

    def _build_user_scoped_cognitive_prompt(
        self, targets: list[dict] | None = None
    ) -> str:
        """Build a prompt for per-user scoped cognitive planning sessions.

        ``targets`` is the pre-fetched list from
        ``GET /requests/planning-targets``. Every entry in ``targets`` is a
        milestone the planner MUST progress this cycle — there is no
        choosing between them. The list is already filtered for active
        goals, active milestones with passed start_after dates, and
        no-in-flight-work. The planner just iterates and creates requests.
        """
        if not targets:
            return (
                f"{self._build_cognitive_schedule_prompt()}\n\n"
                "Per-user fan-out execution mode is active for this run.\n"
                "You are operating under a user-scoped key and can only see "
                "one user's memories.\n\n"
                "There is NO PLANNABLE WORK for this user this cycle. The "
                "planning-targets endpoint returned an empty list, which "
                "means: every active goal either has all its milestones "
                "completed, has open in-flight requests already, or has "
                "milestones whose start_after dates are still in the "
                "future.\n\n"
                "Return a concise summary saying 'no work this cycle' and "
                "stop. Do NOT search for goals manually. Do NOT invent "
                "work to fill the cycle.\n"
            )

        # Render the targets as a numbered list the planner consumes
        # verbatim. Each entry includes the structured fields the planner
        # must pass to create_request.
        target_lines: list[str] = []
        for i, t in enumerate(targets, start=1):
            milestone_part = ""
            if t.get("next_milestone_index") is not None:
                milestone_part = (
                    f" — milestone {t['next_milestone_index']}: "
                    f"{t.get('next_milestone_description') or '(no description)'}"
                )
            start_after = t.get("next_milestone_start_after")
            sa_note = f" (start_after={start_after})" if start_after else ""
            target_lines.append(
                f"{i}. goal_id={t['goal_id']}"
                f", goal_milestone_index={t.get('next_milestone_index')}"
                f"\n   goal: {t.get('goal_title') or '(untitled)'}"
                f"{milestone_part}{sa_note}"
                f"\n   suggested_title: {t.get('suggested_title')}"
            )
        targets_block = "\n".join(target_lines)

        return (
            f"{self._build_cognitive_schedule_prompt()}\n\n"
            "Per-user fan-out execution mode is active for this run.\n"
            "You are operating under a user-scoped key and can only see "
            "one user's memories.\n\n"
            "=== ACTIVE MILESTONES TO PROGRESS THIS CYCLE ===\n"
            "The following goal milestones are active, unblocked, and have "
            "no open work yet. You MUST create one tracked request for "
            "each of them. Do NOT pick between them. Do NOT search for "
            "additional goals. The system has already filtered out "
            "everything that is not plannable.\n\n"
            f"{targets_block}\n\n"
            "=== END MILESTONES ===\n\n"
            "For each entry above:\n"
            "1. Call create_request with:\n"
            "     title=<the suggested_title from the entry>\n"
            "     description=<your summary of what to do for the milestone>\n"
            "     source='cognitive'\n"
            "     goal_id=<the entry's goal_id>\n"
            "     goal_milestone_index=<the entry's goal_milestone_index>\n"
            "   The system validates these fields against the goal's "
            "metadata. If you pass a different goal or milestone the call "
            "will be refused.\n"
            "2. Immediately decompose the new request into tasks via "
            "create_task. Every request you create MUST end with at "
            "least one child task.\n"
            "3. If create_request returns status='skipped' with reason "
            "in {'in-flight', 'milestone_not_active'}, that means a "
            "parallel cycle has already started this work. Skip it and "
            "move on — no error.\n\n"
            "Return a concise summary listing every (goal_id, milestone) "
            "you processed and whether each ended in a created request, "
            "a skipped duplicate, or a created task count.\n"
        )

    async def _count_user_cognitive_requests_since(
        self,
        *,
        org_id: str,
        user_id: str,
        since: datetime,
    ) -> int:
        """Count cognitive requests created for a user since a timestamp."""
        try:
            conn = await connect_scoped(DATABASE_URL, organization_id=org_id, user_id=user_id)
        except Exception:
            return 0

        try:
            return await DaemonRepository(conn).count_user_cognitive_requests_since(
                organization_id=org_id,
                user_id=user_id,
                since=since,
            )
        except Exception:
            return 0
        finally:
            await conn.close()

    def _build_cognitive_request_description(self, target: dict[str, Any]) -> str:
        """Build a deterministic request description for a planning target."""
        goal_title = (target.get("goal_title") or "").strip() or "Untitled goal"
        milestone_index = target.get("next_milestone_index")
        milestone_description = (
            target.get("next_milestone_description") or ""
        ).strip() or "Advance the next active milestone."
        target_repo = (target.get("target_repo") or "").strip()
        target_paths = target.get("target_paths") or []
        target_block = ""
        if target_repo:
            target_block += f"\nTarget repository: {target_repo}"
        if target_paths:
            target_block += f"\nTarget paths: {target_paths}"

        header = (
            f"Advance milestone {milestone_index} for goal: {goal_title}\n\n"
            f"Milestone scope:\n{milestone_description}\n\n"
        )
        if target_block:
            header += f"{target_block}\n\n"

        return header + (
            "This request was created deterministically by the daemon cognitive "
            "planner from the server-side planning-targets list. The target "
            "was already filtered as active, unblocked, and without open work.\n\n"
            "Expected outcome:\n"
            "- Produce the deliverable described by the milestone.\n"
            "- If a target repository is provided, persist user-facing deliverables "
            "to that repository as concrete file changes and report the paths and "
            "commit/URL. Memory-only or chat-only outputs do not satisfy repo-backed "
            "milestones.\n"
            "- Keep any project-specific boundaries from the parent goal intact.\n"
            "- Record sources, assumptions, and open questions in the output.\n"
        )

    async def _create_cognitive_request_for_target(
        self,
        *,
        org_id: str,
        user_id: str,
        target: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Create one cognitive request for a pre-filtered planning target.

        The planning-targets endpoint is authoritative: it has already selected
        the next active milestone and filtered out in-flight work. Creating the
        request here avoids relying on a model-side mutating MCP call, which can
        be blocked by Copilot permission protocol changes before the Lucent MCP
        server ever sees the request.
        """
        from lucent.db import init_db
        from lucent.db.requests import RequestRepository

        goal_id = str(target.get("goal_id") or "").strip()
        milestone_index = target.get("next_milestone_index")
        if not goal_id or milestone_index is None:
            return (
                "skipped",
                {
                    "status": "skipped",
                    "reason": "missing_target_fields",
                    "detail": "Planning target lacked goal_id or next_milestone_index.",
                },
            )

        title = (
            target.get("suggested_title")
            or f"{target.get('goal_title') or 'Goal'} M{milestone_index}"
        ).strip()
        description = self._build_cognitive_request_description(target)

        pool = await init_db()
        repo = RequestRepository(pool)
        req = await repo.create_request(
            title=title,
            org_id=org_id,
            description=description,
            source="cognitive",
            created_by=user_id,
            force_pending_approval=True,
            goal_id=goal_id,
            goal_milestone_index=int(milestone_index),
            target_repo=(target.get("target_repo") or None),
            target_paths=(target.get("target_paths") or None),
        )

        if req.get("status") == "skipped":
            return "skipped", req

        try:
            async with pool.acquire() as conn:  # rls: plumbing-only pg_notify (no row reads)
                await DaemonRepository(conn).notify_request_ready(req["id"])
        except Exception as notify_err:
            log(
                "cognitive direct request notify failed "
                f"for {str(req.get('id', ''))[:8]}: {notify_err}",
                "WARN",
            )

        return "created", req

    async def _process_user_rejections(
        self,
        *,
        user_id: str,
        org_id: str,
        scoped_key: str,
        system_message: str,
    ) -> int:
        """Run a scoped LLM session to process a user's rejected requests.

        Rejected requests land in ``rejection_processing`` and need the
        feedback loop closed: read the rejection reason, update the linked
        goal memory, then move the request to ``cancelled`` via
        ``mark_rejection_processed``. This requires LLM reasoning, so we
        fan it out under the user's scoped key. Returns the number of
        rejected requests handed to the session.
        """
        try:
            conn = await connect_scoped(DATABASE_URL, organization_id=org_id, user_id=user_id)
        except Exception as e:
            log(f"Rejection processing DB connect failed: {e}", "WARN")
            return 0
        try:
            rows = await DaemonRepository(conn).list_rejection_processing_requests(
                organization_id=org_id,
                user_id=user_id,
            )
        except Exception as e:
            log(f"Rejection processing query failed: {e}", "WARN")
            return 0
        finally:
            await conn.close()

        if not rows:
            return 0

        lines = []
        for r in rows:
            comment = r.get("approval_comment") or "No reason given"
            lines.append(
                f"- **{r.get('title') or '(untitled)'}** (id: {r['id']})\n"
                f"  Rejection reason: {comment}"
            )
        rejection_block = "\n".join(lines)

        prompt = (
            "You are closing the feedback loop on requests the user "
            "rejected. The following requests are in 'rejection_processing' "
            "and you MUST process each one:\n\n"
            f"{rejection_block}\n\n"
            "For EACH request above:\n"
            "1. Read the rejection reason carefully.\n"
            "2. Call get_request_details(request_id) to find the linked "
            "goal memories.\n"
            "3. Update each linked goal memory based on the feedback:\n"
            "   - If the goal itself is obsolete/already done → set "
            "metadata.status to 'abandoned' with the reason.\n"
            "   - If only the approach was wrong → add the rejection "
            "feedback to the goal's content/progress notes.\n"
            "4. Call mark_rejection_processed(request_id, note=...) to move "
            "the request to 'cancelled'.\n\n"
            "Do NOT create new requests for these goals. Return a brief "
            "summary of what you changed for each request."
        )

        scoped_mcp = dict(MCP_CONFIG)
        scoped_mcp["memory-server"] = _build_scoped_memory_server_config(
            scoped_key=scoped_key,
            memory_scope=MEMORY_SCOPE_USER,
            org_id=str(org_id),
            memory_scope_user_id=str(user_id),
            tools=["*"],
        )

        model, _reason = await _select_model_for_user(
            user_id=user_id,
            org_id=org_id,
            agent_type="planning",
            use_auto=False,  # internal hygiene pass — keep the cheap chain
        )
        await self.run_session(
            f"rejections-{user_id[:8]}",
            system_message,
            prompt,
            model=model,
            mcp_config_override=scoped_mcp,
            audit_context={
                "source": "daemon.rejection_processing",
                "organization_id": org_id,
                "user_id": user_id,
            },
        )
        return len(rows)

    async def _run_cognitive_planning_fanout(
        self,
        *,
        task_id: str,
        org_id: str,
        system_message: str,
        mcp_config_base: dict[str, Any],
    ) -> str:
        """Run per-user cognitive planning fan-out with scoped keys."""
        users = await self._list_active_goal_users(org_id)
        if not users:
            return "Cognitive fan-out: no users with active goals."

        summaries: list[str] = []

        for user_row in users:
            user_id = str(user_row.get("user_id", "")).strip()
            goals_scanned = int(user_row.get("goals_scanned") or 0)
            if not user_id:
                continue

            started = datetime.now(timezone.utc)
            start_ts = time.perf_counter()
            errors: list[str] = []
            requests_created = 0
            targets_count = 0

            try:
                scoped_key = await _mint_scoped_api_key(
                    memory_scope="user",
                    memory_scope_user_id=user_id,
                    org_id=org_id,
                    ttl_minutes=60,
                )
                if not scoped_key:
                    raise RuntimeError("scoped key minting failed")

                # Process any rejected requests for this user FIRST. Rejection
                # handling needs LLM reasoning (interpret the feedback, update
                # the linked goal memory, close the loop) so it runs a scoped
                # session. This must happen even when there are no planning
                # targets — otherwise rejected requests sit in
                # rejection_processing forever.
                rejections_pending = int(user_row.get("rejections_pending") or 0)
                if rejections_pending > 0:
                    try:
                        processed = await self._process_user_rejections(
                            user_id=user_id,
                            org_id=org_id,
                            scoped_key=scoped_key,
                            system_message=system_message,
                        )
                        summaries.append(
                            f"user={user_id[:8]} rejections={rejections_pending} "
                            f"processed={processed}"
                        )
                    except Exception as rej_err:
                        errors.append(f"rejection processing: {rej_err}")
                        log(
                            f"Rejection processing failed for user "
                            f"{user_id[:8]}: {rej_err}",
                            "WARN",
                        )

                # Fetch the planning targets server-side BEFORE invoking
                # the planner. The endpoint scopes results to this user
                # automatically because the key is user-scoped. If there
                # are no targets, we skip the LLM call entirely — saves
                # tokens and time.
                targets = await RequestAPI.list_planning_targets(api_key=scoped_key)
                if targets is None:
                    targets = []
                targets_count = len(targets)

                if not targets:
                    log(
                        f"cognitive fan-out: user {user_id[:8]} has no "
                        "plannable targets — skipping LLM call",
                        "INFO",
                    )
                    if rejections_pending == 0:
                        summaries.append(
                            f"user={user_id[:8]} goals={goals_scanned} "
                            f"targets=0 requests=0 (no work)"
                        )
                    continue

                # Create requests directly from authoritative planning targets.
                # The prior implementation asked the LLM to call the mutating
                # MCP create_request/create_task tools. With newer Copilot CLI
                # builds those mutating MCP calls can fail at the permission
                # layer with "unexpected user permission response" before the
                # Lucent MCP server sees the call, causing the planner to loop
                # forever with targets_count>0 and requests_created=0.
                for target in targets:
                    try:
                        outcome, req = await self._create_cognitive_request_for_target(
                            org_id=org_id,
                            user_id=user_id,
                            target=target,
                        )
                        log(
                            "cognitive_planning_target_request "
                            + json.dumps(
                                {
                                    "user_id": user_id,
                                    "goal_id": target.get("goal_id"),
                                    "goal_milestone_index": target.get(
                                        "next_milestone_index"
                                    ),
                                    "outcome": outcome,
                                    "request_id": str(req.get("id", "")) or None,
                                    "status": req.get("status"),
                                    "reason": req.get("reason"),
                                },
                                sort_keys=True,
                                default=str,
                            )
                        )
                    except Exception as target_err:
                        errors.append(str(target_err))
                        log(
                            "Cognitive planning target create failed "
                            f"for user {user_id[:8]} goal "
                            f"{str(target.get('goal_id', ''))[:8]}: {target_err}",
                            "WARN",
                        )
                requests_created = await self._count_user_cognitive_requests_since(
                    org_id=org_id,
                    user_id=user_id,
                    since=started,
                )
            except Exception as e:
                errors.append(str(e))
                log(f"Cognitive planning fan-out failed for user {user_id[:8]}: {e}", "WARN")
            finally:
                duration_ms = int((time.perf_counter() - start_ts) * 1000)
                log(
                    "cognitive_planning_user_iteration "
                    + json.dumps(
                        {
                            "user_id": user_id,
                            "goals_scanned": goals_scanned,
                            "targets_count": targets_count,
                            "requests_created": requests_created,
                            "errors": errors,
                            "duration_ms": duration_ms,
                        },
                        sort_keys=True,
                    )
                )
                if targets_count > 0 or errors:
                    summaries.append(
                        f"user={user_id[:8]} goals={goals_scanned} "
                        f"targets={targets_count} "
                        f"requests={requests_created} errors={len(errors)}"
                    )

        return "Cognitive fan-out complete: " + "; ".join(summaries)

    async def _list_undecomposed_pending_approval_requests(
        self,
        *,
        org_id: str,
        min_age_seconds: int,
        request_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return non-terminal requests with zero tasks older than min_age_seconds.

        Used by the decomposition backfill so that any request reaching the
        queue has a visible task breakdown — whether it's awaiting human
        approval (`pending_approval`), auto-approved on creation
        (`auto_approved`, e.g. user-source requests), or manually approved
        (`approved`). All three states share the same failure mode: a
        request with zero tasks is incomplete work.
        """

        try:
            conn = await connect_scoped(DATABASE_URL, organization_id=org_id)
        except Exception as e:
            log(f"Decomp backfill DB connect failed: {e}", "WARN")
            return []

        try:
            return await DaemonRepository(conn).list_backfill_decomposition_requests(
                org_id,
                min_age_seconds=min_age_seconds,
                request_id=request_id,
            )
        except Exception as e:
            log(f"Decomp backfill query failed: {e}", "WARN")
            return []
        finally:
            await conn.close()

    async def _create_fallback_decomposition_tasks(
        self,
        request: dict[str, Any],
        session_result: str | None,
        tool_events: list[dict],
    ) -> int:
        """Create deterministic tasks when model-driven decomposition produces none."""
        request_id = request.get("request_id", "")
        if not request_id:
            return 0
        specs = self._build_fallback_decomposition_tasks(request)
        created = 0
        for spec in specs:
            task = await RequestAPI.create_task(
                request_id,
                spec["title"],
                agent_type=spec["agent_type"],
                description=spec["description"],
                sequence_order=spec["sequence_order"],
                backend_id=request.get("backend_id"),
            )
            if not task and spec["agent_type"] != "planning":
                task = await RequestAPI.create_task(
                    request_id,
                    spec["title"],
                    agent_type="planning",
                    description=spec["description"],
                    sequence_order=spec["sequence_order"],
                    backend_id=request.get("backend_id"),
                )
            if task:
                created += 1

        excerpt = _redact_secrets((session_result or "")[:2000])
        log(
            "Decomp backfill fallback "
            + json.dumps(
                {
                    "request_id": request_id,
                    "fallback_tasks_created": created,
                    "planned_fallback_tasks": len(specs),
                    "tool_calls": [e.get("tool") for e in tool_events],
                    "response_excerpt": excerpt,
                },
                sort_keys=True,
            ),
            "WARN" if created == 0 else "INFO",
        )
        return created

    def request_decomposition_backfill_has_work(
        self,
        candidates: list[dict[str, Any]],
    ) -> bool:
        """True when the periodic decomposition backfill has queued candidates."""
        return bool(candidates)

    async def _backfill_pending_decomposition(
        self,
        *,
        org_id: str,
        min_age_seconds: int = 300,
        request_id: str | None = None,
    ) -> int:
        """Decompose any non-terminal request older than min_age_seconds with no tasks.

        Returns the number of requests for which decomposition was attempted.
        Each attempt runs as a small focused session under a key scoped to the
        request's owner so the resulting tasks inherit ownership cleanly.

        Concurrency: safe across multiple daemon instances. Each candidate is
        guarded by a PG session-level advisory lock keyed off the request's
        UUID. If another daemon holds the lock, this one skips the request
        and moves on. The in-memory set is just a per-instance fast-path so
        we don't round-trip to the DB for requests we already know we are
        actively decomposing locally.

        Backoff: a request that fails to gain any tasks (planner refused,
        MCP error, scoped-key failure, session crash) is suppressed locally
        for an exponentially growing window so a single bad request can't
        burn through sessions every scheduler tick. Backoff state is
        per-instance — a daemon restart resets it, which is the desired
        recovery path for transient failures.

        Why min_age_seconds defaults to 300: a normal cognitive cycle takes
        30–90 seconds, but slow planner sessions can run longer. Waiting 5
        minutes before backfilling avoids racing a planner that's about to
        call create_task on a request it just created.
        """
        import asyncpg

        if self.draining:
            return 0
        if len(self.active_sessions) >= MAX_CONCURRENT_SESSIONS:
            return 0
        if not MCP_CONFIG.get("memory-server"):
            return 0

        # Per-instance fast-path guard. The DB advisory lock is the source
        # of truth for cross-instance correctness; this just avoids a wasted
        # DB round-trip when our own scheduler tick re-races itself.
        if not hasattr(self, "_decomposing_request_ids"):
            self._decomposing_request_ids = set()
        # Per-instance backoff: request_id -> (next_retry_monotonic, attempts).
        if not hasattr(self, "_decomposition_backoff"):
            self._decomposition_backoff = {}

        candidates = await self._list_undecomposed_pending_approval_requests(
            org_id=org_id,
            min_age_seconds=min_age_seconds,
            request_id=request_id,
        )
        now_mono = time.monotonic()
        filtered: list[dict[str, Any]] = []
        for req in candidates:
            rid = req.get("request_id")
            if not rid:
                continue
            if rid in self._decomposing_request_ids:
                continue
            backoff_until, _attempts = self._decomposition_backoff.get(rid, (0.0, 0))
            if backoff_until > now_mono:
                continue
            filtered.append(req)
        candidates = filtered
        if not self.request_decomposition_backfill_has_work(candidates):
            log(
                json.dumps(
                    {
                        "event_type": "schedule.skipped",
                        "schedule_name": "Request Decomposition Backfill",
                        "reason": "no_undecomposed_requests",
                        "candidate_count": 0,
                    },
                    sort_keys=True,
                ),
                "INFO",
            )
            return 0

        attempted = 0
        for req in candidates:
            request_id = req.get("request_id", "")
            owner_user_id = req.get("created_by", "")
            if not request_id or not owner_user_id:
                continue

            # Acquire the cross-daemon advisory lock on a dedicated connection.
            # The lock is bound to the connection's session, so we MUST keep the
            # connection open for the duration of the decomposition session and
            # release/close in finally. pg_try_advisory_lock returns immediately
            # — if another daemon has it, we skip without waiting.
            lock_conn: asyncpg.Connection | None = None
            try:
                try:
                    lock_conn = await connect_scoped(DATABASE_URL)
                except Exception as e:
                    log(f"Decomp lock connect failed for {request_id[:8]}: {e}", "WARN")
                    continue

                acquired = await DaemonRepository(
                    lock_conn
                ).acquire_decomposition_lock(request_id)
                if not acquired:
                    log(
                        f"Decomp backfill: request {request_id[:8]} already "
                        "being decomposed by another daemon — skipping",
                    )
                    await lock_conn.close()
                    lock_conn = None
                    continue

                # Re-check candidacy under the lock to avoid the TOCTOU window
                # where another daemon finished decomposing this very request
                # between our list query and our lock acquisition.
                still_undecomposed = await DaemonRepository(
                    lock_conn
                ).request_is_still_undecomposed(request_id)
                if not still_undecomposed:
                    await DaemonRepository(lock_conn).release_decomposition_lock(
                        request_id
                    )
                    await lock_conn.close()
                    lock_conn = None
                    # Clear any stale backoff — the request is now decomposed
                    # or no longer eligible.
                    self._decomposition_backoff.pop(request_id, None)
                    continue

                self._decomposing_request_ids.add(request_id)
                start_ts = time.perf_counter()
                tasks_created = 0
                terminal_after_session = False
                errors: list[str] = []
                try:
                    planning_agent = await load_accessible_agent(
                        org_id=org_id,
                        requester_user_id=owner_user_id,
                        agent_type="planning",
                    )
                    planning_skills = []
                    if planning_agent:
                        planning_skills = await load_accessible_skills_for_agent(
                            org_id=org_id,
                            requester_user_id=owner_user_id,
                            agent_id=str(planning_agent["id"]),
                        )
                    try:
                        active_user_context = await _load_request_owner_context(
                            str(owner_user_id), str(org_id)
                        )
                        system_message = await build_subagent_prompt(
                            "planning",
                            "Break a pending_approval request into a visible task list.",
                            active_user_context=active_user_context,
                            resolved_agent=planning_agent,
                            resolved_skills=planning_skills,
                        )
                    except AgentNotFoundError:
                        errors.append(
                            "request owner has no accessible active planning agent"
                        )
                        continue

                    scoped_key = await _mint_scoped_api_key(
                        memory_scope="user",
                        memory_scope_user_id=owner_user_id,
                        org_id=org_id,
                        ttl_minutes=30,
                    )
                    if not scoped_key:
                        raise RuntimeError("scoped key minting failed")

                    scoped_mcp = dict(MCP_CONFIG)
                    scoped_mcp["memory-server"] = _build_scoped_memory_server_config(
                        scoped_key=scoped_key,
                        memory_scope=MEMORY_SCOPE_USER,
                        org_id=str(org_id),
                        memory_scope_user_id=str(owner_user_id),
                        tools=["*"],
                        extra_headers={"X-Lucent-Request-Id": str(request_id)},
                    )

                    prompt = self._build_decomposition_prompt(req)
                    decomposition_model, decomposition_model_reason = await _select_model_for_user(
                        user_id=str(owner_user_id),
                        org_id=str(org_id),
                        agent_type="planning",
                        title=req.get("title"),
                        description=req.get("description"),
                        use_auto=False,  # internal hygiene pass — keep the cheap chain
                    )
                    log(
                        f"Decomp backfill: request {request_id[:8]} model selection: "
                        f"{decomposition_model} ({decomposition_model_reason})",
                        "INFO",
                    )
                    session_name = f"decompose-{request_id[:8]}-{owner_user_id[:8]}"

                    session_result = await self.run_session(
                        session_name,
                        system_message,
                        prompt,
                        model=decomposition_model,
                        mcp_config_override=scoped_mcp,
                        audit_context={
                            "source": "daemon.request_decomposition",
                            "organization_id": str(org_id),
                            "user_id": str(owner_user_id),
                            "request_id": str(request_id),
                        },
                    )
                    if not session_result:
                        errors.append("session produced no output")

                    tasks_created = await self._count_tasks_for_request(
                        request_id,
                        str(org_id),
                    )
                    tool_events = self._session_tool_trackers.pop(session_name, [])
                    if session_result and tasks_created == 0:
                        fallback_created = await self._create_fallback_decomposition_tasks(
                            req,
                            session_result,
                            tool_events,
                        )
                        if fallback_created > 0:
                            tasks_created = await self._count_tasks_for_request(
                                request_id,
                                str(org_id),
                            )
                        else:
                            errors.append("session produced output but no tasks were created")

                    # Defensive post-session check: if the user cancelled or
                    # the request otherwise reached terminal state during the
                    # session, the planner may have created orphan tasks.
                    # The dispatch+claim queries now refuse to run tasks
                    # under terminal parents, so the orphans won't execute,
                    # but log loudly so we notice the pattern.
                    terminal_status = await self._get_request_terminal_status(
                        lock_conn, request_id
                    )
                    if terminal_status:
                        terminal_after_session = True
                        errors.append(
                            f"request reached terminal status "
                            f"'{terminal_status}' during decomposition; "
                            f"any tasks created will not be dispatched"
                        )
                except Exception as e:
                    errors.append(str(e))
                    log(
                        f"Decomp backfill failed for request {request_id[:8]}: {e}",
                        "WARN",
                    )
                finally:
                    self._decomposing_request_ids.discard(request_id)
                    attempted += 1
                    duration_ms = int((time.perf_counter() - start_ts) * 1000)
                    log(
                        "request_decomposed_for_review "
                        + json.dumps(
                            {
                                "request_id": request_id,
                                "owner_user_id": owner_user_id,
                                "tasks_created": tasks_created,
                                "terminal_during_session": terminal_after_session,
                                "errors": errors,
                                "duration_ms": duration_ms,
                            },
                            sort_keys=True,
                        )
                    )
                    # Update backoff: success clears it, failure escalates.
                    if tasks_created > 0 and not terminal_after_session:
                        self._decomposition_backoff.pop(request_id, None)
                    else:
                        prev_until, prev_attempts = self._decomposition_backoff.get(
                            request_id, (0.0, 0)
                        )
                        attempts = prev_attempts + 1
                        # 5min, 15min, 1h, then 1h thereafter (capped). After
                        # the 4th failed attempt we essentially give up until
                        # the daemon restarts.
                        if attempts >= 4:
                            wait_seconds = 24 * 3600
                            log(
                                f"Decomp backfill: request {request_id[:8]} "
                                f"failed {attempts} times — suppressing for 24h "
                                "(restart the daemon to reset)",
                                "WARN",
                            )
                        elif attempts >= 3:
                            wait_seconds = 3600
                        elif attempts >= 2:
                            wait_seconds = 15 * 60
                        else:
                            wait_seconds = 5 * 60
                        self._decomposition_backoff[request_id] = (
                            time.monotonic() + wait_seconds,
                            attempts,
                        )
            finally:
                if lock_conn is not None:
                    try:
                        await DaemonRepository(lock_conn).release_decomposition_lock(
                            request_id
                        )
                    except Exception:
                        pass
                    try:
                        await lock_conn.close()
                    except Exception:
                        pass

        return attempted

    async def _get_request_terminal_status(
        self, conn: "asyncpg.Connection", request_id: str
    ) -> str | None:
        """Return the request's status if it has reached a terminal state, else None."""
        try:
            return await DaemonRepository(conn).get_terminal_request_status(request_id)
        except Exception:
            return None

    async def _count_tasks_for_request(
        self,
        request_id: str,
        org_id: str,
    ) -> int:
        """Count tasks attached to a request — used to verify decomposition outcome."""
        try:
            conn = await connect_scoped(
                DATABASE_URL,
                organization_id=org_id,
            )
        except Exception:
            return 0
        try:
            return await DaemonRepository(conn).count_tasks_for_request(request_id)
        except Exception:
            return 0
        finally:
            await conn.close()

    def _handle_shutdown(self):
        """Handle shutdown signal.

        Signals arrive on the event loop but the handler cannot await, so the
        drain is scheduled as a task. Draining lets an in-flight LLM session
        finish (or release its claim) instead of being cancelled mid-flight —
        which matters most for ephemeral workers being scaled down.
        """
        if self._shutdown_started:
            return
        self._shutdown_started = True
        log("Shutdown signal received")
        self.draining = True
        asyncio.ensure_future(self._begin_shutdown_drain())

    async def _begin_shutdown_drain(self):
        """Drain in-flight work, then let run_forever fall through to stop()."""
        try:
            await self._drain_active_sessions()
        except Exception as error:
            log(f"Shutdown drain failed: {error}", "WARN")
        finally:
            # Setting running=False breaks every `while self.running` loop, so
            # run_forever's FIRST_COMPLETED wait returns and stop() runs.
            self.running = False

    async def stop(self):
        """Stop the daemon, revoke API key, and clean up."""
        log(f"Stopping daemon (instance: {self.instance_id})...")
        self.running = False

        # Mark the instance stopped for each org it registered under, using that
        # org's own credential.
        try:
            for org_id in sorted(API_HEADERS_BY_ORG):
                try:
                    await RequestAPI.mark_instance_stopped(
                        self.instance_id, organization_id=org_id
                    )
                except Exception:
                    continue
        except Exception:
            pass

        # Flush and shut down OTEL telemetry
        if _TELEMETRY_AVAILABLE:
            shutdown_telemetry()

        # Close PG LISTEN connection
        if self._listen_conn and not self._listen_conn.is_closed():
            try:
                await self._listen_conn.close()
            except Exception:
                log("Failed to close PG LISTEN connection during stop", "DEBUG")
            self._listen_conn = None

        # Revoke the daemon's API key — clean up after ourselves
        await _revoke_current_key()

        for session in self.active_sessions:
            try:
                await session.destroy()
            except Exception:
                log("Failed to destroy active session during stop", "DEBUG")
        log("Daemon stopped")
        sys.exit(0)

    # --- Session Management ---

    async def _resolve_session_audit_context(
        self,
        audit_context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Supply the daemon-service identity only for system-owned sessions."""
        from lucent.db import get_pool

        context = dict(audit_context or {})
        organization_id = str(context.get("organization_id") or "")
        if not organization_id:
            organization_id = str(await self._get_daemon_org_id() or "")
            if organization_id:
                context["organization_id"] = organization_id
        if not organization_id:
            raise ModelAccessDeniedError(
                "Refusing to run a daemon session without an organization scope"
            )

        if context.get("user_id"):
            return context

        pool = await get_pool()
        async with pool.acquire() as conn:  # rls: daemon-identity self-heal (system-infra class)
            daemon_user = await _ensure_daemon_service_user(conn, organization_id)
        if not daemon_user or not daemon_user.get("id"):
            raise ModelAccessDeniedError(
                "Refusing to run a daemon session without a daemon service identity"
            )
        context["user_id"] = str(daemon_user["id"])
        context.setdefault("source", "daemon.system")
        return context

    async def run_session(
        self,
        name: str,
        system_message: str,
        prompt: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        mcp_config_override: dict | None = None,
        enable_config_discovery: bool = False,
        hooks: list[dict] | None = None,
        audit_context: dict | None = None,
        expected_surface: dict | None = None,
    ) -> str | None:
        """Run a single Copilot session with the given system message and prompt.

        Each session gets its own CopilotClient for full isolation.
        Args:
            model: Override the default model. If None, uses MODEL config.
            expected_surface: Dispatch-time tool expectations forwarded to the
                engine's composition validator (Layer 2); None/empty = no-op.
        Returns the assistant's final message text, or None on error.
        """
        def record_terminal_outcome(*, completed: bool, error: str | None = None) -> None:
            self._session_terminal_outcomes[name] = {
                "completed": completed,
                "error": error,
            }

        if self.draining:
            log(f"Skipping '{name}' — daemon is draining for restart", "WARN")
            record_terminal_outcome(
                completed=False,
                error="Daemon is draining for source reload",
            )
            return None
        if len(self.active_sessions) >= MAX_CONCURRENT_SESSIONS:
            log(f"Skipping '{name}' — at session limit ({MAX_CONCURRENT_SESSIONS})", "WARN")
            record_terminal_outcome(
                completed=False,
                error="Daemon session capacity is exhausted",
            )
            return None

        audit_context = await self._resolve_session_audit_context(audit_context)
        organization_id = str(audit_context["organization_id"])
        user_id = str(audit_context["user_id"])
        if model is None:
            selected_model, _model_reason = await _select_model_for_user(
                user_id=user_id,
                org_id=organization_id,
            )
        else:
            selected_model = _resolve_default_model(model)
        await _assert_model_accessible_by_user(user_id, organization_id, selected_model)
        effort_label = f", reasoning_effort: {reasoning_effort}" if reasoning_effort else ""
        log(f"Starting session: {name} (model: {selected_model}{effort_label})")
        start_time = time.time()
        status = "success"

        # Start OTEL span for the session
        span_ctx = (
            self._tracer.start_as_current_span(
                "daemon.session",
                attributes={
                    "daemon.session.name": name,
                    "daemon.session.model": selected_model,
                    "daemon.instance_id": self.instance_id,
                },
            )
            if self._tracer
            else None
        )
        span = span_ctx.__enter__() if span_ctx else None

        if self._tracer:
            self._sessions_active.add(1)

        retried_after_auth_failure = False
        retried_after_empty_response = False
        try:
            while True:
                try:
                    inner_kwargs = {
                        "model": selected_model,
                        "mcp_config_override": mcp_config_override,
                        "enable_config_discovery": enable_config_discovery,
                    }
                    if hooks is not None:
                        inner_kwargs["hooks"] = hooks
                    if audit_context is not None:
                        inner_kwargs["audit_context"] = audit_context
                    if expected_surface is not None:
                        inner_kwargs["expected_surface"] = expected_surface
                    if reasoning_effort:
                        inner_kwargs["reasoning_effort"] = reasoning_effort
                    # Run the provider call as its own asyncio task so a user
                    # cancel can interrupt exactly this session. Without the
                    # indirection there is no handle to cancel, and the only
                    # way to stop work would be cancelling the dispatch loop
                    # itself — which would also kill every sibling task.
                    provider_task = asyncio.create_task(
                        self._run_session_inner(
                            name,
                            system_message,
                            prompt,
                            **inner_kwargs,
                        ),
                        name=f"provider-session-{name}",
                    )
                    self._active_session_tasks[name] = provider_task
                    try:
                        result = await asyncio.wait_for(
                            provider_task,
                            timeout=SESSION_TOTAL_TIMEOUT,
                        )
                    finally:
                        self._active_session_tasks.pop(name, None)
                    terminal_outcome = self._session_terminal_outcomes.get(name)
                    if result and not (terminal_outcome or {}).get("completed"):
                        status = "error"
                        record_terminal_outcome(
                            completed=False,
                            error=(terminal_outcome or {}).get("error")
                            or "Provider returned a response without an explicit completion event",
                        )
                        log(
                            f"Session '{name}' returned text without a completion event",
                            "ERROR",
                        )
                        if span:
                            span.set_attribute("daemon.session.error", "missing_completion_event")
                        return None
                    if not result:
                        if retried_after_empty_response:
                            status = "error"
                            if not (terminal_outcome or {}).get("error"):
                                record_terminal_outcome(
                                    completed=False,
                                    error="Provider returned no response after retry",
                                )
                            log(
                                f"Session '{name}' returned no response after retry",
                                "ERROR",
                            )
                            if span:
                                span.set_attribute("daemon.session.error", "empty_response")
                            return None
                        retried_after_empty_response = True
                        log(
                            f"Session '{name}' returned no response; retrying once",
                            "WARN",
                        )
                        continue
                    if span:
                        span.set_attribute("daemon.session.output_length", len(result) if result else 0)
                    return result
                except AuthFailureDetectedError as e:
                    if retried_after_auth_failure:
                        status = "error"
                        log(
                            f"Session '{name}' encountered repeated MCP auth failures after retry: {e}",
                            "ERROR",
                        )
                        if span:
                            span.set_attribute("daemon.session.error", "auth_recovery_failed")
                        return None

                    log(
                        f"Session '{name}' detected MCP auth failure; attempting key recovery and single retry",
                        "WARN",
                    )
                    retried_after_auth_failure = True
                    if mcp_config_override:
                        refreshed = await _refresh_scoped_memory_server_config(
                            mcp_config_override
                        )
                        if not refreshed:
                            status = "error"
                            record_terminal_outcome(
                                completed=False,
                                error="Could not refresh scoped memory-server credentials",
                            )
                            log(
                                f"Session '{name}' could not refresh scoped memory-server credentials",
                                "ERROR",
                            )
                            if span:
                                span.set_attribute(
                                    "daemon.session.error", "scoped_auth_recovery_failed"
                                )
                            return None
                        mcp_config_override = refreshed
                    else:
                        recovered = await _handle_auth_failure(self.instance_id)
                        if not recovered:
                            status = "error"
                            record_terminal_outcome(
                                completed=False,
                                error="Could not recover MCP credentials",
                            )
                            log(f"Session '{name}' could not recover MCP credentials", "ERROR")
                            if span:
                                span.set_attribute("daemon.session.error", "auth_recovery_failed")
                            return None
                    log(f"Session '{name}' recovered MCP credentials; retrying once", "INFO")
                    continue
                except asyncio.TimeoutError:
                    status = "timeout"
                    record_terminal_outcome(
                        completed=False,
                        error=f"Session hard timeout after {SESSION_TOTAL_TIMEOUT}s",
                    )
                    log(
                        f"Session '{name}' HARD TIMEOUT after {SESSION_TOTAL_TIMEOUT}s — "
                        "session lifecycle hung (likely during client.start or create_session)",
                        "ERROR",
                    )
                    if span:
                        span.set_attribute("daemon.session.error", "timeout")
                    return None
                except ModelNotAvailableError:
                    status = "error"
                    raise  # Let the caller handle model-not-available specifically
                except asyncio.CancelledError:
                    # A cancel that *we* initiated for a user lands here as
                    # CancelledError on the provider task. Convert it into a
                    # typed outcome so the dispatch loop records a clean
                    # 'cancelled' and keeps working. Anything else (shutdown,
                    # source reload) must keep propagating: those
                    # cancellations are meant to unwind this whole loop.
                    if name in self._cancelled_sessions:
                        self._cancelled_sessions.discard(name)
                        status = "cancelled"
                        record_terminal_outcome(
                            completed=False, error="Cancelled by user request"
                        )
                        log(f"Session '{name}' cancelled by user request", "INFO")
                        if span:
                            span.set_attribute(
                                "daemon.session.error", "cancelled_by_user"
                            )
                        raise TaskCancelledByUserError() from None
                    status = "error"
                    raise
                except Exception as e:
                    status = "error"
                    record_terminal_outcome(completed=False, error=f"Session failed: {e}")
                    log(f"Session '{name}' failed: {e}", "ERROR")
                    if span:
                        span.set_attribute("daemon.session.error", str(e)[:200])
                    return None
        finally:
            duration = time.time() - start_time
            if self._tracer:
                self._sessions_active.add(-1)
                self._sessions_total.add(1, attributes={"status": status, "model": selected_model})
                self._session_duration.record(duration, attributes={"session_name": name, "status": status})
            if span_ctx:
                span_ctx.__exit__(None, None, None)

    async def _run_session_inner(
        self,
        name: str,
        system_message: str,
        prompt: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        mcp_config_override: dict | None = None,
        enable_config_discovery: bool = False,
        hooks: list[dict] | None = None,
        audit_context: dict | None = None,
        expected_surface: dict | None = None,
    ) -> str | None:
        """Inner session runner — uses the LLM engine abstraction.

        Falls back to direct CopilotClient if the engine module isn't available
        (e.g. when running the daemon standalone outside the package).
        """
        selected_model = _resolve_default_model(model)

        if _LLM_ENGINE_AVAILABLE:
            # Keep memory-server always available; all other MCP servers are requester-scoped.
            effective_mcp = mcp_config_override or MCP_CONFIG
            return await self._run_via_engine(
                name,
                system_message,
                prompt,
                selected_model,
                reasoning_effort=reasoning_effort,
                mcp_config_override=effective_mcp,
                enable_config_discovery=enable_config_discovery,
                hooks=hooks,
                audit_context=audit_context,
                expected_surface=expected_surface,
            )
        elif _COPILOT_SDK_AVAILABLE:
            return await self._run_via_copilot_direct(
                name,
                system_message,
                prompt,
                selected_model,
                reasoning_effort=reasoning_effort,
                mcp_config_override=mcp_config_override,
                enable_config_discovery=enable_config_discovery,
            )
        else:
            log("No LLM engine available — install lucent or github-copilot-sdk", "ERROR")
            return None

    @staticmethod
    def _is_mcp_auth_failure_message(message: str | None) -> bool:
        """Classify MCP tool output/error text as auth failure when possible."""
        if not message:
            return False
        text = message.lower()
        return (
            "unauthorized: invalid or expired credentials" in text
            or ("unauthorized" in text and "invalid or expired credentials" in text)
            or ('"code": -32001' in text and "unauthorized" in text)
            or "status_code=401" in text
            or '"status_code": 401' in text
            or " 401 " in text
            or "http 401" in text
        )

    async def _run_via_engine(
        self,
        name: str,
        system_message: str,
        prompt: str,
        model: str,
        reasoning_effort: str | None = None,
        mcp_config_override: dict | None = None,
        enable_config_discovery: bool = False,
        hooks: list[dict] | None = None,
        audit_context: dict | None = None,
        expected_surface: dict | None = None,
    ) -> str | None:
        """Run session using the LLM engine abstraction layer."""
        if _LLM_ENGINE_AVAILABLE:
            try:
                from lucent.llm.engine_resolution import resolve_engine

                resolution = await resolve_engine(
                    model,
                    org_id=str((audit_context or {}).get("organization_id") or "") or None,
                    agent_type=(audit_context or {}).get("agent_type"),
                    task_backend_id=(audit_context or {}).get("backend_id"),
                )
                engine = resolution.engine
                # The engine consumes the resolved backend row itself (local
                # provider base URL / auth, BYOK, model provider). Passing only
                # the engine name silently drops provider injection and sends
                # e.g. a claude_code+ollama task at the native Anthropic API.
                if resolution.backend is not None:
                    audit_context = {
                        **(audit_context or {}),
                        "engine_backend": resolution.backend,
                    }
                log(
                    "Engine resolved: "
                    f"{getattr(engine, 'name', 'unknown')} "
                    f"(source={resolution.source}, "
                    f"backend={(resolution.backend or {}).get('name') or '-'})",
                    "INFO",
                )
            except Exception as exc:
                from lucent.llm.engine_resolution import OrganizationProviderMissing

                if isinstance(exc, OrganizationProviderMissing) or (
                    audit_context or {}
                ).get("backend_id"):
                    # An explicit pin is a promise. So is tenant ownership: an
                    # organization with no provider must not run on a default
                    # that belongs to another tenant. Falling back here would
                    # do exactly that (and, for local backends, with the wrong
                    # credentials). Fail the task instead.
                    log(
                        "Engine backend resolution failed: "
                        f"{exc}",
                        "ERROR",
                    )
                    raise
                engine = get_engine_for_model(model)
        else:
            engine = get_engine()
        session_id = f"engine-session-{name}"
        self.active_sessions.append(session_id)
        terminal_outcome: dict[str, str | bool | None] = {
            "completed": False,
            "error": None,
        }
        self._session_terminal_outcomes[name] = terminal_outcome

        # Initialize MCP memory-tool tracker for this session
        tracker: list[dict] = []
        self._session_mcp_trackers[name] = tracker
        tool_tracker: list[dict] = []
        self._session_tool_trackers[name] = tool_tracker
        audit_tasks: list[asyncio.Task] = []
        tool_call_inputs: dict[str, dict | str] = {}

        # In-flight output: forward streamed assistant text to the activity
        # page so a running task shows what it is actually writing. Inert for
        # auxiliary sessions (fusion candidates, continuations, fan-out).
        live_output = build_live_output_writer(
            audit_context,
            database_url=DATABASE_URL,
            log=log,
        )
        if live_output.task_id:
            log(f"Live output streaming enabled for task {live_output.task_id[:8]}")

        async def flush_live_output_soon() -> None:
            """Persist buffered deltas if enough has accumulated."""
            if not live_output.should_flush():
                return
            try:
                await live_output.flush()
            except Exception:
                log("Live output flush failed", "DEBUG")

        async def live_output_ticker() -> None:
            """Flush on a clock so a pause mid-sentence still reaches the page.

            The delta callback only flushes when enough text has piled up. A
            model that streams a sentence and then thinks for a while would
            leave the reader looking at a stale partial line, so this ticks
            independently of the stream.
            """
            while True:
                await asyncio.sleep(LIVE_OUTPUT_FLUSH_SECONDS)
                await flush_live_output_soon()

        live_ticker_task: asyncio.Task | None = None
        if live_output.task_id:
            live_ticker_task = asyncio.create_task(
                live_output_ticker(), name=f"live-output-ticker-{name}"
            )

        try:

            async def audit_stream_tool_result(event: SessionEvent) -> None:
                from lucent.llm.engine_registry import capabilities_for

                if not capabilities_for(engine).native_agent_loop or not event.tool_name:
                    return
                try:
                    from lucent.db import init_db
                    from lucent.db.tool_audit import ToolAuditRepository, classify_tool_result

                    status, failure_class, error_message = classify_tool_result(
                        event.tool_output
                    )
                    pool = await init_db()
                    repo = ToolAuditRepository(pool)
                    await repo.log_tool_call(
                        tool_name=event.tool_name,
                        status=status,
                        source="daemon.session_event",
                        input_payload=tool_call_inputs.get(event.tool_name, {}),
                        output_payload=event.tool_output,
                        failure_class=failure_class,
                        error_message=error_message,
                        context={**(audit_context or {}), "engine": getattr(engine, "name", "")},
                    )
                except Exception:
                    log("Failed to audit daemon tool event", "DEBUG")

            async def record_stream_usage(event: SessionEvent) -> None:
                context = audit_context or {}
                organization_id = context.get("organization_id")
                user_id = context.get("user_id")
                if not organization_id or not user_id or not event.usage:
                    return
                try:
                    # Session-level token totals (fusion dispatch aggregates
                    # candidates from here); bookkeeping never breaks the stream.
                    totals = self._session_usage_totals.setdefault(
                        name, {"input_tokens": 0, "output_tokens": 0}
                    )
                    totals["input_tokens"] += int(event.usage.get("input_tokens") or 0)
                    totals["output_tokens"] += int(event.usage.get("output_tokens") or 0)
                except Exception:
                    log("Failed to track session usage totals", "DEBUG")
                try:
                    from lucent.db import init_db
                    from lucent.db.token_usage import TokenUsageRepository

                    pool = await init_db()
                    await TokenUsageRepository(pool).record(
                        organization_id=organization_id,
                        user_id=user_id,
                        session_id=context.get("session_id"),
                        turn_id=context.get("turn_id"),
                        message_id=context.get("message_id"),
                        model=model,
                        engine=getattr(engine, "name", "unknown"),
                        usage=event.usage,
                    )
                except Exception:
                    log("Failed to record daemon token usage", "DEBUG")

            def on_event(event: SessionEvent) -> None:
                etype = event.type.value
                if event.type == SessionEventType.MESSAGE:
                    if event.content:
                        log(f"  [{name}] message: {event.content[:200]}...", "STREAM")
                elif event.type == SessionEventType.MESSAGE_DELTA:
                    # Cheapest possible path: buffer now, write later from a
                    # background task so a slow database never backpressures
                    # the model stream.
                    live_output.append(event.content)
                    if live_output.should_flush():
                        audit_tasks.append(
                            asyncio.create_task(flush_live_output_soon())
                        )
                elif event.type == SessionEventType.ERROR:
                    terminal_outcome["error"] = event.content or "Provider session error"
                    log(f"  [{name}] error: {event.content}", "ERROR")
                    if self._is_mcp_auth_failure_message(event.content):
                        raise AuthFailureDetectedError(
                            f"MCP auth error during session '{name}': {event.content}"
                        )
                elif event.type == SessionEventType.TOOL_CALL:
                    log(f"  [{name}] event: tool.call tool={event.tool_name}", "STREAM")
                    normalized_tool = _normalize_tool_name(event.tool_name)
                    tool_tracker.append({
                        "tool": normalized_tool or event.tool_name,
                        "raw_tool": event.tool_name,
                        "input": event.tool_input or event.content or {},
                        "timestamp": time.time(),
                    })
                    if event.tool_name:
                        tool_call_inputs[event.tool_name] = event.tool_input or event.content or {}
                    # Track memory-server tool calls for observability
                    if _is_memory_server_tool(event.tool_name):
                        params_summary = _summarize_memory_tool_params(
                            event.tool_name, event.tool_input or {}
                        )
                        tracker.append({
                            "tool": normalized_tool or event.tool_name,
                            "raw_tool": event.tool_name,
                            "params": params_summary,
                            "timestamp": time.time(),
                        })
                        log(
                            f"  [{name}] mcp.memory_tool: {event.tool_name} "
                            f"params={{{params_summary}}}",
                        )
                elif event.type == SessionEventType.TOOL_RESULT:
                    output = _redact_secrets(event.tool_output[:50]) if event.tool_output else ""
                    log(
                        f"  [{name}] event: tool.result tool={event.tool_name} output={output}",
                        "STREAM",
                    )
                    audit_tasks.append(asyncio.create_task(audit_stream_tool_result(event)))
                    if self._is_mcp_auth_failure_message(event.tool_output):
                        raise AuthFailureDetectedError(
                            f"MCP auth failure on tool '{event.tool_name}' in session '{name}'"
                        )
                elif event.type == SessionEventType.USAGE:
                    audit_tasks.append(asyncio.create_task(record_stream_usage(event)))
                elif event.type == SessionEventType.SESSION_IDLE:
                    if terminal_outcome["error"] is None:
                        terminal_outcome["completed"] = True
                    log(f"  [{name}] event: {etype}", "STREAM")
                elif event.type != SessionEventType.MESSAGE_DELTA:
                    log(f"  [{name}] event: {etype}", "STREAM")

            result = await engine.run_session_streaming(
                model=model,
                system_message=system_message,
                prompt=prompt,
                mcp_config=mcp_config_override or MCP_CONFIG,
                on_event=on_event,
                timeout=SESSION_TOTAL_TIMEOUT,
                idle_timeout=SESSION_IDLE_TIMEOUT,
                reasoning_effort=reasoning_effort,
                hooks=hooks,
                audit_context={
                    **(audit_context or {}),
                    "source": (audit_context or {}).get("source", "daemon.session"),
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "engine": getattr(engine, "name", "unknown"),
                },
                enable_config_discovery=enable_config_discovery,
                **(
                    # Layer-2 composition validation is only understood by engines
                    # that declare expected_surface support (LangChain today).
                    # Pass it only when set and supported so a coding-engine
                    # fallback doesn't TypeError.
                    {"expected_surface": expected_surface}
                    if expected_surface is not None
                    and _engine_supports_expected_surface(engine)
                    else {}
                ),
            )

            if not terminal_outcome["completed"] and not terminal_outcome["error"]:
                terminal_outcome["error"] = "Provider stream ended without a completion response"

            if result:
                log(f"Session '{name}' completed ({len(result)} chars)")
                log(f"--- {name} full output ---\n{result}\n--- end {name} ---", "THOUGHT")
            else:
                log(f"Session '{name}' completed (no response)")
            return result
        except asyncio.CancelledError:
            terminal_outcome["error"] = "Provider session was cancelled"
            raise
        except Exception as error:
            terminal_outcome["error"] = f"Provider session failed: {error}"
            raise
        finally:
            if live_ticker_task is not None:
                live_ticker_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await live_ticker_task
            if audit_tasks:
                await asyncio.gather(*audit_tasks, return_exceptions=True)
            # Scratch row is not history: once this session ends the durable
            # text belongs to the task result, so drop the live copy. Inert
            # writers (auxiliary sessions) have nothing to delete.
            with contextlib.suppress(Exception):
                await live_output.close()
            if session_id in self.active_sessions:
                self.active_sessions.remove(session_id)

    async def _run_via_copilot_direct(
        self,
        name: str,
        system_message: str,
        prompt: str,
        model: str,
        reasoning_effort: str | None = None,
        mcp_config_override: dict | None = None,
        enable_config_discovery: bool = False,
    ) -> str | None:
        """Legacy fallback: run session using CopilotClient directly."""
        client = None
        terminal_outcome: dict[str, str | bool | None] = {
            "completed": False,
            "error": None,
        }
        self._session_terminal_outcomes[name] = terminal_outcome

        try:
            # Honor COPILOT_CLI_PATH / auto-detect the user's installed CLI
            # so this fallback path sees the same models the engine does.
            try:
                from lucent.llm.copilot_engine import create_copilot_client
            except Exception:
                raise RuntimeError("Copilot engine module is unavailable")
            client = create_copilot_client(log_level="warning")
            await client.start()

            session = await client.create_session(
                on_permission_request=PermissionHandler.approve_all,
                model=model,
                reasoning_effort=reasoning_effort,
                system_message=SystemMessageReplaceConfig(
                    mode="replace", content=system_message
                ),
                mcp_servers=mcp_config_override or MCP_CONFIG,
                enable_config_discovery=enable_config_discovery,
            )
            self.active_sessions.append(session)

            try:
                response_parts = []
                done = asyncio.Event()
                last_activity = time.time()

                def on_event(event):
                    nonlocal last_activity
                    last_activity = time.time()
                    etype = event.type.value if hasattr(event.type, "value") else str(event.type)

                    if etype == "assistant.message":
                        content = getattr(event.data, "content", None)
                        if content:
                            response_parts.append(content)
                            log(f"  [{name}] message: {content[:200]}...", "STREAM")
                    elif etype == "assistant.message_delta":
                        pass
                    elif etype == "session.idle":
                        if terminal_outcome["error"] is None:
                            terminal_outcome["completed"] = True
                        done.set()
                    elif "error" in etype.lower():
                        error_message = getattr(event.data, "message", str(event.data)[:200])
                        terminal_outcome["error"] = error_message or "Provider session error"
                        log(
                            f"  [{name}] error event: {etype} - {error_message}",
                            "ERROR",
                        )
                        if self._is_mcp_auth_failure_message(error_message):
                            raise AuthFailureDetectedError(
                                f"MCP auth error during session '{name}': {error_message}"
                            )
                        done.set()
                    else:
                        detail = ""
                        if hasattr(event.data, "tool_name"):
                            detail = f" tool={event.data.tool_name}"
                        elif hasattr(event.data, "name"):
                            detail = f" name={event.data.name}"
                        if hasattr(event.data, "output"):
                            output = str(event.data.output)[:300]
                            detail += f" output={output}"
                            if self._is_mcp_auth_failure_message(output):
                                raise AuthFailureDetectedError(
                                    f"MCP auth failure in tool output for session '{name}'"
                                )
                        elif hasattr(event.data, "result"):
                            result_str = str(event.data.result)[:300]
                            detail += f" result={result_str}"
                            if self._is_mcp_auth_failure_message(result_str):
                                raise AuthFailureDetectedError(
                                    f"MCP auth failure in tool result for session '{name}'"
                                )
                        log(f"  [{name}] event: {etype}{detail}", "STREAM")

                session.on(on_event)
                await session.send(prompt)

                # Activity-based timeout loop
                start_time = time.time()
                while not done.is_set():
                    elapsed = time.time() - start_time
                    if elapsed >= SESSION_TOTAL_TIMEOUT:
                        terminal_outcome["error"] = (
                            f"Session hard timeout after {int(elapsed)}s"
                        )
                        log(f"Session '{name}' {terminal_outcome['error']}", "WARN")
                        break
                    idle_elapsed = time.time() - last_activity
                    wait_time = min(SESSION_IDLE_TIMEOUT - idle_elapsed, SESSION_TOTAL_TIMEOUT - elapsed, 10.0)
                    if wait_time <= 0:
                        terminal_outcome["error"] = (
                            f"Session idle timeout after {SESSION_IDLE_TIMEOUT}s of inactivity "
                            f"(total: {int(elapsed)}s)"
                        )
                        log(f"Session '{name}' {terminal_outcome['error']}", "WARN")
                        break
                    try:
                        await asyncio.wait_for(done.wait(), timeout=max(wait_time, 0.1))
                    except asyncio.TimeoutError:
                        idle_elapsed = time.time() - last_activity
                        if idle_elapsed >= SESSION_IDLE_TIMEOUT:
                            terminal_outcome["error"] = (
                                f"Session idle timeout after {SESSION_IDLE_TIMEOUT}s of inactivity "
                                f"(total: {int(time.time() - start_time)}s)"
                            )
                            log(f"Session '{name}' {terminal_outcome['error']}", "WARN")
                            break
                        continue

                try:
                    await session.destroy()
                except Exception:
                    log(f"Failed to destroy session '{name}'", "DEBUG")
            finally:
                if session in self.active_sessions:
                    self.active_sessions.remove(session)

            result = "\n".join(response_parts) if response_parts else None
            if not terminal_outcome["completed"] and not terminal_outcome["error"]:
                terminal_outcome["error"] = "Provider stream ended without a completion response"
            if result:
                log(f"Session '{name}' completed ({len(result)} chars)")
                log(f"--- {name} full output ---\n{result}\n--- end {name} ---", "THOUGHT")
            else:
                log(f"Session '{name}' completed (no response)")
            return result

        except asyncio.CancelledError:
            terminal_outcome["error"] = "Provider session was cancelled"
            raise
        except Exception as e:
            terminal_outcome["error"] = f"Provider session failed: {e}"
            log(f"Session '{name}' failed: {e}", "ERROR")
            return None
        finally:
            await self._force_cleanup_client(client)

    async def _force_cleanup_client(self, client):
        """Clean up a CopilotClient, using force_stop as fallback."""
        if not client:
            return
        try:
            await asyncio.wait_for(client.stop(), timeout=10)
        except (asyncio.TimeoutError, Exception):
            try:
                await client.force_stop()
            except Exception:
                log("Failed to force-stop Copilot client", "DEBUG")

    async def _dispatch_tracked_tasks(self, max_tasks: int = 2):
        """Dispatch tasks from the new request tracking queue."""
        async def _start_owned(task_id: str):
            try:
                return await RequestAPI.start_task(task_id, instance_id=self.instance_id)
            except TypeError:
                # Backwards-compatible for tests that monkeypatch old signatures.
                return await RequestAPI.start_task(task_id)

        async def _fail_owned(task_id: str, error: str, result: str | None = None):
            try:
                return await RequestAPI.fail_task(
                    task_id,
                    error,
                    instance_id=self.instance_id,
                    result=result,
                )
            except TypeError:
                return await RequestAPI.fail_task(task_id, error)

        async def _complete_owned(task_id: str, result: str, **kwargs):
            try:
                return await RequestAPI.complete_task(
                    task_id,
                    result,
                    instance_id=self.instance_id,
                    **kwargs,
                )
            except TypeError:
                return await RequestAPI.complete_task(task_id, result, **kwargs)

        async def _needs_review_owned(
            task_id: str,
            error: str,
            result: str | None = None,
            result_summary: str | None = None,
        ):
            try:
                return await RequestAPI.mark_task_needs_review(
                    task_id,
                    error,
                    instance_id=self.instance_id,
                    result=result,
                    result_summary=result_summary,
                )
            except TypeError:
                return await RequestAPI.mark_task_needs_review(task_id, error)

        async def _release_owned(task_id: str):
            try:
                return await RequestAPI.release_task(task_id, instance_id=self.instance_id)
            except TypeError:
                return await RequestAPI.release_task(task_id)

        async def _finalize_tracked_task_result(
            *,
            task: dict,
            task_id: str,
            agent_type: str,
            result: str | None,
            validation_tool_counts: dict | None = None,
            selected_model: str | None = None,
            org_id: str | None = None,
            requesting_user_id: str | None = None,
            provided_result_structured: dict | None = None,
            result_summary_prefix: str | None = None,
            superseded: SupersededAttempt | None = None,
            terminal_summary: str | None = None,
        ):
            """Validate → contract-process → complete/fail for a finished session.

            Shared by the normal single-model path and the fusion branch (a
            fusion dispatch finalizes its winner through this same tail —
            the WINNER's tool counts feed required-tool validation, and its
            comparison prefix is prepended to the stored summary). Behavior
            is identical to the inline span it replaced.
            """
            # Validate. `superseded` tells the failure scan that this pass
            # replaced an earlier attempt and therefore opens by naming what
            # that attempt missed — prose about the replaced attempt, not the
            # final outcome.
            success, reason = self._validate_task_result(
                result,
                task=task,
                tool_counts=validation_tool_counts or {},
                superseded=superseded is not None,
            )
            # Validation, structured extraction, and the review pipeline above
            # all see the final attempt only; the provenance header exists for
            # readers of `tasks.result` and is added at persistence time (after
            # any contract repair has replaced `result`).

            if success:
                output_contract = task.get("output_contract")
                output_result = process_task_output(result, output_contract)
                repair_displacement: SupersededAttempt | None = None
                repair_replaced_answer = False

                if output_result["validation_status"] in ("invalid", "extraction_failed"):
                    on_failure = (output_contract or {}).get("on_failure", "fallback")
                    max_retries = int((output_contract or {}).get("max_retries", 1) or 0)

                    if on_failure == "retry_then_fallback" and max_retries > 0:
                        repair_text = await self._repair_structured_output(
                            task_id,
                            result,
                            output_contract,
                            selected_model,
                            org_id,
                            requesting_user_id,
                        )
                        if repair_text:
                            repair_result = process_task_output(repair_text, output_contract)
                            if repair_result["validation_status"] == "valid":
                                output_result = repair_result
                                output_result["validation_status"] = "repair_succeeded"
                                repair_replaced_answer = True
                                # The repair output replaces the model's answer
                                # wholesale, so the displaced text is preserved
                                # durably BEFORE the replacement is persisted.
                                displaced_text = result or ""
                                if displaced_text.strip():
                                    displaced_attempt = SupersededAttempt(
                                        text=displaced_text,
                                        attempt=(
                                            superseded.attempt + 1
                                            if superseded is not None
                                            else 1
                                        ),
                                        total_attempts=(
                                            superseded.total_attempts
                                            if superseded is not None
                                            else 1
                                        ),
                                        reason=REASON_STRUCTURED_OUTPUT_REPAIR,
                                    )
                                    displaced_event = await record_superseded_attempt(
                                        displaced_attempt,
                                        list_events=lambda: RequestAPI.get_task_events(
                                            task_id
                                        ),
                                        add_event=lambda event_type, detail, metadata: (
                                            RequestAPI.add_event(
                                                task_id, event_type, detail, metadata
                                            )
                                        ),
                                        match_text=True,
                                    )
                                    if displaced_event is not None:
                                        repair_displacement = displaced_attempt.with_event(
                                            str(displaced_event.get("id") or "") or None
                                        )
                                    else:
                                        # The durable record could not be written.
                                        # Dropping the answer here would lose the
                                        # only copy of text that never reached the
                                        # database, so keep both and say so.
                                        log(
                                            f"Task {task_id[:8]}: could not persist "
                                            "the answer displaced by structured "
                                            "repair; keeping both texts in result",
                                            "ERROR",
                                        )
                                        repair_replaced_answer = False
                                        result = (
                                            f"{displaced_text.rstrip()}\n\n"
                                            "--- Structured output repair ---\n\n"
                                            f"{repair_text}"
                                        )
                                if repair_replaced_answer:
                                    result = repair_text
                                    await RequestAPI.add_event(
                                        task_id,
                                        STRUCTURED_REPAIR_EVENT_TYPE,
                                        "Output did not match the task's JSON Schema; "
                                        "a repair session produced the structured "
                                        "output.",
                                        {
                                            "displaced_event_id": (
                                                repair_displacement.event_id
                                                if repair_displacement is not None
                                                else None
                                            ),
                                            "displaced_chars": len(displaced_text),
                                        },
                                    )

                    # If validation still failed after policy actions, either fail or fallback.
                    if output_result["validation_status"] not in ("valid", "repair_succeeded"):
                        if on_failure == "fail":
                            await _fail_owned(
                                task_id,
                                "Output validation failed: "
                                f"{output_result.get('validation_errors')}",
                            )
                            return
                        output_result["validation_status"] = "fallback_used"
                        output_result["result_structured"] = None
                        log(f"Task {task_id[:8]}: validation failed, using text fallback", "WARN")

                # A contract-derived structured payload wins; when there was
                # none (and only fusion passes one in), keep the executor's
                # typed payload so downstream steps can read it.
                stored_structured = output_result.get("result_structured")
                if stored_structured is None and provided_result_structured is not None:
                    stored_structured = provided_result_structured
                # Computed after contract repair so a repaired `result` is what
                # gets persisted. The repair notice makes the replacement
                # visible to a reader of `result` alone.
                stored_result = apply_superseded_header(result, superseded)
                stored_result = apply_repair_notice(
                    stored_result,
                    repair_displacement,
                    replaced=repair_replaced_answer,
                )
                stored_summary = output_result.get("result_summary")
                if repair_replaced_answer:
                    # The terminal state is "repaired", not "the model answered
                    # this"; say so even when the contract supplied a summary.
                    summary_parts = [
                        build_repair_replacement_summary(repair_displacement)
                    ]
                    if stored_summary:
                        summary_parts.append(stored_summary)
                    if terminal_summary:
                        summary_parts.append(terminal_summary)
                    stored_summary = "\n".join(summary_parts)
                    if result_summary_prefix:
                        stored_summary = f"{result_summary_prefix}\n{stored_summary}"
                # A supersession terminal state is only supplied when the
                # output contract did not already supply its own summary.
                elif terminal_summary and not stored_summary:
                    stored_summary = terminal_summary
                elif result_summary_prefix:
                    stored_summary = (
                        f"{result_summary_prefix}\n{stored_summary}"
                        if stored_summary
                        else result_summary_prefix
                    )

                completed = await _complete_owned(
                    task_id,
                    stored_result,
                    result_structured=stored_structured,
                    result_summary=stored_summary,
                    validation_status=output_result.get("validation_status", "not_applicable"),
                    validation_errors=output_result.get("validation_errors"),
                )
                if completed is None:
                    # The write-back failed after its retry budget. The result
                    # only exists in this process, so say so loudly — a silent
                    # None here is how a finished task became a task that looked
                    # like it was still running for an hour.
                    log(
                        f"Task {task_id[:8]} finished but its result could NOT be "
                        "persisted; the claim is released so it can be retried",
                        "ERROR",
                    )
                    await RequestAPI.add_event(
                        task_id,
                        "result_persist_failed",
                        "Session finished but the completion could not be written "
                        "to the server. The claim was released for retry.",
                    )
                    # Releasing the claim lets the reaper/queue pick it up again
                    # instead of leaving a row that heartbeats forever.
                    with contextlib.suppress(Exception):
                        await _release_owned(task_id)
                    return

                if self._is_request_review_task(task):
                    try:
                        await self._process_request_review_task(task, result or "")
                    except Exception as review_err:
                        log(
                            f"Review processing failed for task {task_id[:8]}: {review_err}; "
                            "marking request for manual review",
                            "WARN",
                        )
                        review_request_id = str(task.get("request_id", ""))
                        if review_request_id:
                            await RequestAPI.update_request_status(review_request_id, "review")
                        await RequestAPI.add_event(
                            task_id,
                            "request_review_processing_failed",
                            f"Automatic review processing failed: {review_err}",
                        )

                log(
                    f"Tracked task {task_id[:8]} completed "
                    f"({len(stored_result) if stored_result else 0} chars)"
                )
                if self._tracer:
                    self._tasks_completed_total.add(1, attributes={"status": "success", "agent_type": agent_type})
            else:
                if self._is_request_review_task(task):
                    await self._handle_review_task_failure(task, reason, result)
                    if self._tracer:
                        self._tasks_completed_total.add(
                            1, attributes={"status": "manual_review", "agent_type": agent_type}
                        )
                else:
                    await RequestAPI.add_event(
                        task_id,
                        "validation_failed",
                        reason,
                        {"result_excerpt": (result or "")[:2000]},
                    )
                    await _fail_owned(
                        task_id,
                        reason,
                        result=apply_superseded_header(result, superseded),
                    )
                    log(f"Tracked task {task_id[:8]} failed: {reason}", "WARN")
                    if self._tracer:
                        self._tasks_completed_total.add(
                            1, attributes={"status": "failed", "agent_type": agent_type}
                        )

        # Ensure requests that reached review status have a review task queued.
        await self._ensure_request_review_tasks()

        pending = await RequestAPI.get_pending_tasks()
        if not pending:
            return

        log(f"Found {len(pending)} tracked tasks in queue")
        dispatched = 0

        for task in pending:
            if dispatched >= max_tasks:
                log(f"Tracked task cap reached ({max_tasks}), deferring rest to next cycle")
                break

            task_id = str(task["id"])
            agent_type = task.get("agent_type", "code")
            task_model = task.get("model")  # per-task model override
            task_reasoning_effort = task.get("reasoning_effort")
            title = task.get("title", "")
            description = task.get("description", title)
            # Fetch parent request context and completed sibling results
            request_id = str(task.get("request_id", ""))
            org_id = str(task.get("organization_id", ""))
            requesting_user_id = task.get("requesting_user_id")
            if requesting_user_id is None and request_id and org_id:
                req_row = await RequestAPI.get_request(request_id)
                if req_row:
                    requesting_user_id = req_row.get("created_by")
            if not requesting_user_id:
                reason = "Task missing requesting_user_id and parent request creator"
                await _fail_owned(task_id, reason)
                await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                continue
            requesting_user_id = str(requesting_user_id)

            # Explicit task kind (migration 141) with legacy inference. The
            # kind is what selects the executor; decision_config/fusion_config
            # are compatibility aliases during the migration window.
            task_kind = str(task.get("task_kind") or "").strip().lower()
            if not task_kind:
                task_kind = (
                    "decision"
                    if task.get("decision_config")
                    else "fusion"
                    if task.get("fusion_config")
                    else "agent"
                )
            if task_kind not in {"agent", "decision", "fusion", "script"}:
                reason = (
                    f"Unknown task kind '{task_kind}' — no executor is "
                    "registered for it"
                )
                await _fail_owned(task_id, reason)
                await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                continue

            # Decision-step branch: a task of kind 'decision' is executed by a
            # System One decision model without a chat session. Sits before
            # chat model selection deliberately — decision models are never
            # routed through _select_model_for_user / the engine factory, and
            # this branch must never fall through to the generic path.
            decision_cfg = (
                task.get("execution_config") or task.get("decision_config")
                if task_kind == "decision"
                else task.get("decision_config")
            ) or {}
            if isinstance(decision_cfg, str):
                try:
                    decision_cfg = json.loads(decision_cfg) or {}
                except (TypeError, ValueError):
                    decision_cfg = {}
            if task_kind == "decision" and not decision_cfg:
                reason = (
                    "Decision task is missing execution_config/decision_config"
                )
                await _fail_owned(task_id, reason)
                await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                continue
            if decision_cfg:
                if self.draining:
                    log("Dispatch is draining for source reload; leaving remaining tasks pending")
                    break
                try:
                    decision_model = await decision_step.resolve_user_decision_model(
                        user_id=requesting_user_id,
                        org_id=org_id,
                        explicit_model=task_model or decision_cfg.get("model"),
                    )
                except decision_step.ModelAccessDeniedError as exc:
                    reason = f"Decision dispatch denied: {exc}"
                    log(f"Task {task_id[:8]} {reason}", "WARN")
                    await _fail_owned(task_id, reason)
                    await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                    continue
                self._claim_operations += 1
                try:
                    claimed = await RequestAPI.claim_task(task_id, self.instance_id)
                finally:
                    self._claim_operations -= 1
                if not claimed:
                    continue
                if not await self._task_matches_bound_org(claimed):
                    continue
                try:
                    await RequestAPI.update_task_model_settings(
                        task_id, model=decision_model
                    )
                    started = await _start_owned(task_id)
                    if not started:
                        await _release_owned(task_id)
                        continue
                    await RequestAPI.add_event(
                        task_id,
                        "decision_dispatched",
                        f"Decision step dispatched to {decision_model}",
                    )
                    if self._tracer:
                        self._tasks_dispatched_total.add(
                            1, attributes={"agent_type": "decision-step"}
                        )
                    dispatched += 1
                    await decision_step.run_decision_step(
                        task=dict(task),
                        decision_config=decision_cfg,
                        model_id=decision_model,
                        org_id=org_id,
                        requesting_user_id=requesting_user_id,
                        on_complete=lambda result, **kw: _complete_owned(
                            task_id, result, **kw
                        ),
                        on_fail=_fail_owned,
                        on_needs_review=_needs_review_owned,
                    )
                except Exception as exc:
                    await _fail_owned(task_id, f"Decision step failed: {exc}")
                continue

            # Script branch: a task of kind 'script' runs a program directly in
            # an approved sandbox template. It never selects a model, loads an
            # agent definition, or opens a chat session — the executor owns the
            # sandbox lifecycle and hands its terminal outcome to the same
            # complete/fail callbacks as every other dispatched task.
            if task_kind == "script":
                if self.draining:
                    log("Dispatch is draining for source reload; leaving remaining tasks pending")
                    break
                script_cfg = task.get("execution_config")
                if isinstance(script_cfg, str):
                    try:
                        script_cfg = json.loads(script_cfg)
                    except (TypeError, ValueError):
                        script_cfg = {}
                script_cfg = script_cfg or {}
                script_sandbox_cfg = task.get("sandbox_config")
                if isinstance(script_sandbox_cfg, str):
                    try:
                        script_sandbox_cfg = json.loads(script_sandbox_cfg)
                    except (TypeError, ValueError):
                        script_sandbox_cfg = None
                if not script_cfg:
                    reason = "Script task is missing execution_config"
                    await _fail_owned(task_id, reason)
                    await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                    continue
                # Dispatch-time entitlement re-check, before the task is
                # claimed or any sandbox work begins. Authoring can be long
                # before the run (a stored workflow action), so an organization
                # that was entitled then and is not now must not execute: the
                # task fails with the capability named and nothing is
                # provisioned. The org comes from the task row, inside the
                # probe — never from this branch's locals.
                entitlement_failure = (
                    await script_executor.script_entitlement_failure(task)
                )
                if entitlement_failure:
                    reason = (
                        "Script task refused at dispatch: "
                        f"{entitlement_failure['detail']}"
                    )
                    await RequestAPI.add_event(
                        task_id,
                        "dispatch_denied",
                        reason,
                        entitlement_failure,
                    )
                    await _fail_owned(task_id, reason)
                    continue
                if not script_sandbox_cfg and task.get("sandbox_template_id"):
                    # A task authored with only a template id (a workflow
                    # action, for example) carries no config snapshot. Resolve
                    # it the same way the agent branch does, so a script task
                    # is not failed for the shape of its authoring surface.
                    script_sandbox_cfg = await self._resolve_sandbox_template(
                        str(task["sandbox_template_id"]),
                        org_id=org_id,
                        requesting_user_id=requesting_user_id,
                    )
                if not script_sandbox_cfg:
                    reason = (
                        "Script task has no resolved sandbox_config — an "
                        "approved sandbox_template_id is required"
                    )
                    await _fail_owned(task_id, reason)
                    await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                    continue
                self._claim_operations += 1
                try:
                    claimed = await RequestAPI.claim_task(task_id, self.instance_id)
                finally:
                    self._claim_operations -= 1
                if not claimed:
                    continue
                if not await self._task_matches_bound_org(claimed):
                    continue
                try:
                    started = await _start_owned(task_id)
                    if not started:
                        await _release_owned(task_id)
                        continue
                    await RequestAPI.add_event(
                        task_id,
                        "script_dispatched",
                        "Script task dispatched to the sandbox executor",
                        {
                            "source": script_cfg.get("source"),
                            "sandbox_template_id": (
                                str(task.get("sandbox_template_id"))
                                if task.get("sandbox_template_id")
                                else None
                            ),
                        },
                    )
                    if self._tracer:
                        self._tasks_dispatched_total.add(
                            1, attributes={"agent_type": "script"}
                        )
                    dispatched += 1

                    async def _complete_script(
                        completed_task_id: str,
                        result: str,
                        **complete_kwargs,
                    ):
                        """Complete a script task, honoring a flow gate if present.

                        The gate is evaluated from the validated structured
                        result before the completion is written so the gate
                        outcome is part of the task's terminal summary. A gate
                        that stops is a successful decision: the task still
                        completes, then the remaining flow is short-circuited.
                        A gate that passes changes nothing.
                        """
                        gate = flow_gate.evaluate_gate(
                            task, complete_kwargs.get("result_structured")
                        )
                        if not (gate.configured and gate.stop):
                            return await _complete_owned(
                                completed_task_id, result, **complete_kwargs
                            )
                        complete_kwargs["result_summary"] = gate.summary(
                            complete_kwargs.get("result_summary")
                        )
                        completed = await _complete_owned(
                            completed_task_id, result, **complete_kwargs
                        )
                        if completed is not None:
                            await flow_gate.propagate_flow_stop(
                                task=task,
                                outcome=gate,
                                request_id=request_id,
                            )
                        return completed

                    await script_executor.run_script_task(
                        daemon=self,
                        task=dict(task),
                        execution_config=script_cfg,
                        sandbox_config=script_sandbox_cfg,
                        org_id=org_id,
                        request_id=request_id,
                        requesting_user_id=requesting_user_id,
                        sequence_order=int(task.get("sequence_order") or 0),
                        on_complete=_complete_script,
                        on_fail=_fail_owned,
                    )
                except Exception as exc:
                    await _fail_owned(task_id, f"Script task failed: {exc}")
                continue

            # Auto model selection (flag-gated, default off): the sentinel
            # or an unset model routes through the decision-model arbiter;
            # selection_out surfaces what happened for the task events below.
            auto_selection: dict = {}
            try:
                selected_model, model_reason = await _select_model_for_user(
                    user_id=requesting_user_id,
                    org_id=org_id,
                    agent_type=agent_type,
                    title=title,
                    description=description,
                    explicit_model=task_model,
                    task=dict(task),
                    selection_out=auto_selection,
                )
            except ModelAccessDeniedError as exc:
                reason = f"Model dispatch denied: {exc}"
                log(f"Task {task_id[:8]} {reason}", "WARN")
                await _fail_owned(task_id, reason)
                await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                continue
            choice_obj = auto_selection.get("choice")
            if auto_selection.get("sentinel") and not auto_selection.get("engaged"):
                # Authoring accepted the sentinel, so the flag flipped off
                # mid-queue: degrade like fusion_disabled, never strand it.
                log(f"Task {task_id[:8]} auto selection disabled; default chain", "WARN")
                await RequestAPI.add_event(
                    task_id,
                    "model_auto_disabled",
                    'Auto model selection is disabled — resolving model "auto" '
                    "via the normal default chain",
                    {"trigger": auto_selection.get("trigger")},
                )
            elif choice_obj is not None:
                await RequestAPI.add_event(
                    task_id,
                    "model_auto_selected",
                    model_auto.selection_event_detail(choice_obj),
                    model_auto.selection_event_metadata(
                        choice_obj, trigger=auto_selection.get("trigger") or ""
                    ),
                )

            if task_reasoning_effort:
                try:
                    from lucent.model_registry import validate_reasoning_effort

                    effort_error = validate_reasoning_effort(
                        selected_model,
                        task_reasoning_effort,
                    )
                except Exception as exc:
                    effort_error = f"reasoning-effort validator unavailable: {exc}"
                if effort_error:
                    log(
                        f"Task {task_id[:8]} reasoning_effort '{task_reasoning_effort}' "
                        f"is invalid for model '{selected_model}': {effort_error}; "
                        "using provider default",
                        "WARN",
                    )
                    task_reasoning_effort = None

            # Claim it atomically
            if self.draining:
                log("Dispatch is draining for source reload; leaving remaining tasks pending")
                break
            self._claim_operations += 1
            try:
                claimed = await RequestAPI.claim_task(task_id, self.instance_id)
            finally:
                self._claim_operations -= 1
            if not claimed:
                continue
            if not await self._task_matches_bound_org(claimed):
                continue

            # Persist the resolved model before dispatch so it's recorded even if the task fails
            await RequestAPI.update_task_model_settings(
                task_id,
                model=selected_model,
                reasoning_effort=task_reasoning_effort,
            )

            effort_label = (
                f" reasoning_effort={task_reasoning_effort}" if task_reasoning_effort else ""
            )
            log(
                f"Dispatching tracked task {task_id[:8]} to {agent_type} "
                f"model={selected_model}{effort_label}: {title[:80]}...",
                request_id=task_id,
                user_id=requesting_user_id,
            )
            if not task_model:
                log(f"Task {task_id[:8]} model selection: {model_reason}", "DEBUG")
            if self._tracer:
                self._tasks_dispatched_total.add(1, attributes={"agent_type": agent_type})

            task_context = ""
            if request_id:
                req_desc, sibling_results = await RequestAPI.get_request_context(request_id)
                context_parts = []
                if req_desc:
                    req_title = task.get("request_title", "")
                    context_parts.append(
                        f"--- PARENT REQUEST ---\n"
                        f"Title: {req_title}\n"
                        f"Description: {req_desc}"
                    )
                if sibling_results:
                    context_parts.append(
                        f"--- COMPLETED SIBLING TASK RESULTS ---\n"
                        f"The following tasks in this request have already completed. "
                        f"Use these results directly — do not re-search for this information.\n\n"
                        f"{sibling_results}"
                    )
                output_contract = task.get("output_contract")
                if output_contract:
                    schema_str = json.dumps(output_contract.get("json_schema", {}), indent=2)
                    context_parts.append(
                        "--- OUTPUT CONTRACT ---\n"
                        "This task requires structured output. After your analysis and work, "
                        "you MUST include a JSON block wrapped in <task_output> tags that "
                        "conforms to the following schema:\n\n"
                        f"```json\n{schema_str}\n```\n\n"
                        "Format your response as normal prose/analysis, then include the "
                        "structured output at the end of your response:\n\n"
                        "<task_output>\n"
                        "{... your JSON output matching the schema above ...}\n"
                        "</task_output>\n\n"
                        "The structured output will be validated against the schema and passed "
                        "to downstream tasks. Include a 'summary' field in your JSON if the "
                        "schema allows it — this helps downstream tasks get context efficiently."
                    )
                task_context = "\n\n".join(context_parts)

                # Inject relevant technical memories if request targets a repo
                if request_id:
                    try:
                        tech_context = await self._get_technical_context_for_request(request_id)
                        if tech_context:
                            task_context = task_context + "\n\n" + tech_context if task_context else tech_context
                    except Exception as e:
                        log(f"Technical context injection failed (non-fatal): {e}", "DEBUG")

            # Build and run the sub-agent
            agent_def_id = task.get("agent_definition_id")
            sandbox_config = task.get("sandbox_config")
            # Defensive: if sandbox_config is a string (double-encoded JSON), parse it
            if isinstance(sandbox_config, str):
                try:
                    import json as _sc_json
                    sandbox_config = _sc_json.loads(sandbox_config)
                except Exception:
                    sandbox_config = None
            task_output_mode = task.get("output_mode")
            task_commit_approved = bool(task.get("commit_approved", False))
            sandbox_template_id = task.get("sandbox_template_id")
            sandbox_id = None
            task_sandbox_reused = False
            task_sandbox_runtime_config = None
            sandbox_keepalive_task: asyncio.Task | None = None

            # Resolve a template fresh at dispatch. Task rows retain a config snapshot
            # for traceability, but retries must receive template corrections such as
            # a supported base image for an allowlisted network policy.
            if sandbox_template_id:
                task_sandbox_config = sandbox_config
                sandbox_config = await self._resolve_sandbox_template(
                    str(sandbox_template_id),
                    org_id=org_id,
                    requesting_user_id=requesting_user_id,
                )
                if sandbox_config:
                    sandbox_config, rejected_overrides = _apply_sandbox_template_overrides(
                        sandbox_config, task_sandbox_config
                    )
                    if rejected_overrides:
                        log(
                            f"Task {task_id[:8]} ignored unsupported sandbox template "
                            f"overrides: {sorted(rejected_overrides)}",
                            "WARN",
                        )
            if sandbox_config and task_output_mode and not sandbox_config.get("output_mode"):
                sandbox_config = dict(sandbox_config)
                sandbox_config["output_mode"] = task_output_mode
            if sandbox_config and task_commit_approved and not sandbox_config.get("commit_approved"):
                sandbox_config = dict(sandbox_config)
                sandbox_config["commit_approved"] = True

            try:
                agent_data = await load_accessible_agent(
                    org_id=org_id,
                    requester_user_id=requesting_user_id,
                    agent_type=agent_type,
                    agent_definition_id=str(agent_def_id) if agent_def_id else None,
                )
                if not agent_data:
                    # Resolve display name for better error messages
                    user_display = requesting_user_id
                    try:
                        async with httpx.AsyncClient(timeout=5) as client:
                            resp = await client.get(
                                f"{API_BASE}/users/{requesting_user_id}",
                                headers=API_HEADERS,
                            )
                            if resp.status_code == 200:
                                user_display = resp.json().get("display_name") or requesting_user_id
                    except Exception:
                        pass
                    raise AgentNotFoundError(
                        f"No accessible approved agent definition for '{agent_type}' "
                        f"for requesting user {user_display}."
                    )
                skills = await load_accessible_skills_for_agent(
                    org_id=org_id,
                    requester_user_id=requesting_user_id,
                    agent_id=str(agent_data["id"]),
                )
                mcp_servers = await load_accessible_mcp_servers_for_agent(
                    org_id=org_id,
                    requester_user_id=requesting_user_id,
                    agent_id=str(agent_data["id"]),
                )
                hooks = await load_accessible_hooks_for_agent(
                    org_id=org_id,
                    requester_user_id=requesting_user_id,
                    agent_id=str(agent_data["id"]),
                )
                managed_tools = await load_accessible_managed_tools_for_agent(
                    org_id=org_id,
                    requester_user_id=requesting_user_id,
                    agent_id=str(agent_data["id"]),
                )
            except AgentNotFoundError as exc:
                log(f"Tracked task {task_id[:8]} failed: {exc}", "WARN")
                await _fail_owned(task_id, str(exc))
                await RequestAPI.add_event(task_id, "agent_not_found", str(exc))
                continue

            try:
                active_user_context = await _load_request_owner_context(
                    requesting_user_id, org_id
                )
                system_message = await build_subagent_prompt(
                    agent_type,
                    description,
                    task_context=task_context,
                    active_user_context=active_user_context,
                    agent_definition_id=str(agent_def_id) if agent_def_id else None,
                    resolved_agent=agent_data,
                    resolved_skills=skills,
                    resolved_tools=managed_tools,
                )
            except AgentNotFoundError as exc:
                log(f"Tracked task {task_id[:8]} failed: {exc}", "WARN")
                await _fail_owned(task_id, str(exc))
                await RequestAPI.add_event(
                    task_id, "agent_not_found", f"No approved definition for agent '{agent_type}'"
                )
                continue

            # Build requester-scoped MCP config for this task
            task_mcp_config = {}
            task_enable_config_discovery = False
            # A connector whose credential this requester has not added is a setup
            # step, not a fault: record it, skip that server, and keep the rest of
            # the task's tool surface. Letting a KeyError escape here killed the
            # whole dispatch, so one unconfigured connector cost the task every
            # other tool.
            missing_mcp_credentials: dict[str, list[str]] = {}
            if mcp_servers:
                set_current_user({"id": requesting_user_id, "organization_id": org_id})
                try:
                    provider = await get_secret_provider()
                    for server in mcp_servers:
                        raw_server_type = (server.get("server_type") or "http").lower()
                        if raw_server_type in {
                            "copilot_github",
                            "copilot_builtin_github",
                            "copilot-builtin-github",
                            "github_builtin",
                            "github-builtin",
                        }:
                            # Marker definition: approving and granting this MCP server
                            # allows the Copilot runtime to expose its bundled GitHub
                            # MCP tools via SDK config discovery. No external process
                            # or token env vars are needed for this mode.
                            task_enable_config_discovery = True
                            continue
                        # `sse` is a remote transport, not a local process. Treating
                        # it as stdio spawned a command that does not exist.
                        server_type = "stdio" if raw_server_type == "stdio" else raw_server_type
                        if server_type in ("http", "sse"):
                            resolved_headers: dict[str, Any] = {}
                            missing = False
                            for key, value in (server.get("headers") or {}).items():
                                if isinstance(value, str):
                                    try:
                                        resolved_headers[key] = await resolve_runtime_value(value)
                                    except (KeyError, ValueError) as exc:
                                        missing_mcp_credentials.setdefault(
                                            str(server.get("name") or server.get("id")), []
                                        ).append(str(exc))
                                        missing = True
                                        break
                                else:
                                    resolved_headers[key] = value
                            if missing:
                                continue
                            conf = {
                                "type": server_type,
                                "url": await resolve_runtime_value(server["url"]),
                                "headers": resolved_headers,
                                "tools": server.get("allowed_tools") or ["*"],
                            }
                        else:
                            conf = {
                                "type": server_type,
                                "command": await resolve_runtime_value(server.get("command") or ""),
                                "args": [
                                    (await resolve_runtime_value(a)) if isinstance(a, str) else a
                                    for a in (server.get("args") or [])
                                ],
                                "env": await resolve_secret_env_vars(
                                    server.get("env_vars") or {},
                                    provider,
                                ),
                                "tools": server.get("allowed_tools") or ["*"],
                            }
                        task_mcp_config[f"mcp-{server['id']}"] = conf
                finally:
                    set_current_user(None)

            if missing_mcp_credentials:
                # Tell the sub-agent why a connector it was granted is missing, so
                # it asks the requester to add the secret instead of reporting that
                # the capability does not exist.
                _lines = [
                    "## Connectors needing this user's credentials",
                    (
                        "Granted to this agent but not connected, because the "
                        "requesting user has not added the required secret. Tell them "
                        "to add it in Settings -> Secrets, then retry. Do not claim the "
                        "service is unavailable."
                    ),
                    "",
                ]
                for _name, _reasons in sorted(missing_mcp_credentials.items()):
                    _lines.append(f"- {_name}: " + "; ".join(dict.fromkeys(_reasons)))
                system_message = f"{system_message}\n\n" + "\n".join(_lines)
                log(
                    f"Task {task_id}: {len(missing_mcp_credentials)} connector(s) "
                    "need the requester's credentials",
                    "INFO",
                )

            # Determine memory scope for this task.
            #
            # Security model: a sub-agent executing a task MUST only see
            # what the requesting user can see. We mint a user-scoped key
            # for the request's creator so all memory ops run within that
            # user's ACL — including reads of linked goals, writes of new
            # memories, and updates of existing ones. The agent cannot read
            # other users' private memories regardless of prompt content.
            #
            # The previous behavior — falling back to the daemon's unscoped
            # key for tasks like post-completion review — broke this model
            # by giving sub-agents org-wide read access. That's reverted.
            # Per-user scope is the security boundary; nothing exempts it.
            #
            # Org-shared-only is reserved for future system-level org maintenance
            # where there's no single owning user.
            _request_title = ""
            if request_id:
                try:
                    _req = await RequestAPI.get_request(request_id)
                    _request_title = (_req or {}).get("title", "")
                except Exception:
                    pass

            _scope_type: str | None
            _scope_user: str | None
            _override_scope = _get_required_memory_scope(title, _request_title)
            if _override_scope == MEMORY_SCOPE_ORG_SHARED_ONLY:
                # System maintenance task — operates on shared org memories only.
                _scope_type = MEMORY_SCOPE_ORG_SHARED_ONLY
                _scope_user = None
            else:
                # Default and overwhelmingly the common case: scope to the
                # request's owning user. This holds even for auto-created
                # post-completion review tasks, which previously bypassed
                # scoping and ran with daemon org-wide access.
                _scope_type = MEMORY_SCOPE_USER
                _scope_user = requesting_user_id

            if MCP_CONFIG.get("memory-server"):
                _scoped_key = await _mint_scoped_api_key(
                    memory_scope=_scope_type,
                    memory_scope_user_id=_scope_user,
                    org_id=org_id,
                    ttl_minutes=60,
                )
                if _scoped_key:
                    task_mcp_config["memory-server"] = _build_scoped_memory_server_config(
                        scoped_key=_scoped_key,
                        memory_scope=_scope_type,
                        org_id=str(org_id),
                        memory_scope_user_id=_scope_user,
                        tools=_memory_server_tools_for_task(
                            agent_type,
                            title,
                            _request_title,
                            description,
                        ),
                        extra_headers={
                            "X-Lucent-Agent-Definition-Id": str(agent_data["id"]),
                            "X-Lucent-Task-Id": str(task_id),
                            "X-Lucent-Request-Id": str(request_id) if request_id else "",
                        },
                    )
                    if managed_tools:
                        for tool_name in _MANAGED_TOOL_RUNTIME_TOOLS:
                            if tool_name not in task_mcp_config["memory-server"]["tools"]:
                                task_mcp_config["memory-server"]["tools"].append(tool_name)
                    log(f"Task {task_id[:8]} using {_scope_type} scoped key"
                        f" (user: {_scope_user[:8] if _scope_user else 'shared'})")
                else:
                    # Mint failure is a security-sensitive event — refuse to
                    # dispatch rather than silently fall back to a key with
                    # broader access than the user is entitled to.
                    reason = (
                        f"Failed to mint {_scope_type} scoped key for "
                        f"requesting user {requesting_user_id[:8]}"
                    )
                    log(reason, "ERROR")
                    await _fail_owned(task_id, reason)
                    await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                    continue

            # Dispatch-time composition surface: always emit task-level
            # telemetry for what this dispatch actually composed. The managed
            # tool carrier is task_mcp_config["memory-server"] — when the
            # daemon's MCP_CONFIG is transiently wiped, the scoped-server
            # block above is skipped and the carrier (and every granted
            # managed tool with it) silently vanishes from the surface. The
            # event makes that visible; the refusal makes it fatal.
            _carrier_tools = (
                task_mcp_config.get("memory-server", {}).get("tools") or []
            )
            _surface = compose_task_tool_surface(
                carrier_tools=_carrier_tools,
                managed_tool_names=[t.get("name") for t in (managed_tools or [])],
            )
            try:
                await RequestAPI.add_event(
                    task_id,
                    "composition_surface",
                    (
                        f"composed tools={_surface['composed_tool_count']}, "
                        f"run_managed_tool={_surface['run_managed_tool']}, "
                        f"granted={_surface['granted_tool_names']}"
                    ),
                    {
                        "composed_tool_count": _surface["composed_tool_count"],
                        "run_managed_tool": _surface["run_managed_tool"],
                        "granted_tool_names": _surface["granted_tool_names"],
                    },
                )
            except Exception as exc:
                log(
                    f"Task {task_id[:8]} composition_surface event failed: {exc}",
                    "WARN",
                )
            if _surface["granted_tool_names"] and not _surface["run_managed_tool"]:
                reason = (
                    f"Refusing dispatch: agent '{agent_type}' carries "
                    f"{len(_surface['granted_tool_names'])} managed tool grant(s) "
                    f"({_surface['granted_tool_names']}) but the MCP config carrier "
                    f"is absent — run_managed_tool would not exist in the composed "
                    f"surface (likely MCP_CONFIG wipe; granted tools silently lost)."
                )
                log(reason, "ERROR")
                await _fail_owned(task_id, reason)
                await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                continue

            # Layer 2 expectations: when the task carries managed-tool grants,
            # the engine-side surface check must require the carrier. None for
            # grant-free dispatches keeps the engine validator a no-op
            # (empty-allowlist semantics) so grant-free sessions are never
            # blocked by Layer 2.
            _expected_surface = (
                {"run_managed_tool": True} if _surface["granted_tool_names"] else None
            )

            started = await _start_owned(task_id)
            if not started:
                reason = "Task could not transition from claimed to running"
                log(f"Task {task_id[:8]} start failed: {reason}", "ERROR")
                await _release_owned(task_id)
                await RequestAPI.add_event(task_id, "start_failed", reason)
                continue
            await RequestAPI.add_event(
                task_id,
                "agent_dispatched",
                f"Dispatched to {agent_type} agent",
                {"agent_type": agent_type, "instance_id": self.instance_id},
            )

            # Special handling: Cognitive Planning schedule runs as per-user fan-out.
            # We intentionally bypass a single unscoped planner session so each user
            # gets planning against their private goals via scoped keys.
            #
            # IMPORTANT: only the original planning task on the schedule's request
            # should fan out. Auto-created post-completion review tasks live on the
            # same request and would otherwise also trigger fan-out, completing the
            # review with garbage output and leaving the request stuck in `review`
            # — which then spawns another review task next cycle, ad infinitum.
            if (
                _request_title.replace("[Scheduled] ", "") == "Cognitive Planning"
                and not self._is_request_review_task(task)
            ):
                try:
                    fanout_result = await self._run_cognitive_planning_fanout(
                        task_id=task_id,
                        org_id=org_id,
                        system_message=system_message,
                        mcp_config_base=task_mcp_config,
                    )
                    await _complete_owned(task_id, fanout_result[:4000])
                except Exception as e:
                    await _fail_owned(task_id, f"Cognitive planning fan-out failed: {e}")
                    await RequestAPI.add_event(
                        task_id,
                        "fanout_failed",
                        f"Cognitive planning fan-out failed: {e}",
                    )
                dispatched += 1
                continue

            schedule_title = _request_title.replace("[Scheduled] ", "")
            # Same invariant as the Cognitive Planning branch above: only the
            # original scheduled task fans out. The auto-created post-completion
            # review task lives on the same request, so without this guard it
            # would run the fan-out instead of performing its review.
            if (
                schedule_title in {"Learning Extraction", "Experience Compression"}
                and not self._is_request_review_task(task)
            ):
                try:
                    fanout_result = await self._run_memory_maintenance_fanout(
                        task_id=task_id,
                        request_id=request_id,
                        org_id=org_id,
                        schedule_title=schedule_title,
                        agent_type=agent_type,
                        system_message=system_message,
                        description=description,
                        model=selected_model,
                        reasoning_effort=task_reasoning_effort,
                        mcp_config_base=task_mcp_config,
                        enable_config_discovery=task_enable_config_discovery,
                        hooks=hooks,
                        agent_definition_id=str(agent_data["id"]),
                        skill_names=[s.get("name") for s in skills if s.get("name")],
                    )
                    await _complete_owned(task_id, fanout_result[:4000])
                except Exception as e:
                    await _fail_owned(task_id, f"{schedule_title} fan-out failed: {e}")
                    await RequestAPI.add_event(
                        task_id,
                        "fanout_failed",
                        f"{schedule_title} fan-out failed: {e}",
                    )
                dispatched += 1
                continue

            # Fusion: N candidate chat sessions + decision-model arbiter,
            # executed inside this one dispatch (flag-gated, default off).
            # A disabled or unsupported fusion task falls through to the
            # normal single-model path below so an admin flipping a flag
            # mid-flight never strands a queued task.
            fusion_config = (
                task.get("execution_config") or task.get("fusion_config")
                if task_kind == "fusion"
                else task.get("fusion_config")
            )
            if isinstance(fusion_config, str) and fusion_config.strip():
                try:
                    fusion_config = json.loads(fusion_config)
                except (TypeError, ValueError):
                    fusion_config = None
            if task_kind == "fusion" and not fusion_config:
                reason = "Fusion task is missing execution_config/fusion_config"
                await _fail_owned(task_id, reason)
                await RequestAPI.add_event(task_id, "dispatch_denied", reason)
                dispatched += 1
                continue
            if fusion_config:
                fusion_mode = str(fusion_config.get("mode") or "")
                if fusion_mode not in ("best_of_n", "synthesize"):
                    # Malformed hand-edit (authoring validates this): fail
                    # loud rather than silently run a different executor
                    # than authored.
                    _fusion_reason = (
                        f"Fusion config has an invalid mode "
                        f"{fusion_config.get('mode')!r} — a fusion task must "
                        "carry a mode the executor supports"
                    )
                    await _fail_owned(task_id, _fusion_reason)
                    await RequestAPI.add_event(task_id, "fusion_failed", _fusion_reason)
                    dispatched += 1
                    continue
                try:
                    _fusion_mode_enabled = (
                        runtime_settings.fusion_synthesis_enabled(organization_id=org_id)
                        if fusion_mode == "synthesize"
                        else runtime_settings.fusion_best_of_n_enabled(organization_id=org_id)
                    )
                except Exception as flag_error:
                    log(f"Task {task_id[:8]} fusion flag read failed: {flag_error}", "WARN")
                    _fusion_mode_enabled = False
                _fusion_unsupported: list[str] = []
                if sandbox_config:
                    _fusion_unsupported.append("sandboxed task")
                if agent_type == "decision-step":
                    _fusion_unsupported.append("decision-step agent")
                if task_policy.required_task_tool_names(agent_type, title, description):
                    _fusion_unsupported.append("agent requires specific tool calls")
                if not _fusion_mode_enabled:
                    await RequestAPI.add_event(
                        task_id,
                        "fusion_disabled",
                        f"Fusion mode '{fusion_mode}' is disabled — running the "
                        "normal single-model path",
                        {"mode": fusion_mode},
                    )
                elif _fusion_unsupported:
                    await RequestAPI.add_event(
                        task_id,
                        "fusion_unsupported",
                        f"Fusion cannot run this task ({', '.join(_fusion_unsupported)}) "
                        "— running the normal single-model path",
                        {"mode": fusion_mode, "reasons": _fusion_unsupported},
                    )
                else:
                    await RequestAPI.add_event(
                        task_id,
                        "fusion_dispatched",
                        f"Fusion dispatched ({fusion_mode})",
                        {"mode": fusion_mode},
                    )
                    try:
                        _fusion_accessible = [
                            model.id
                            for model in await _accessible_models_for_user(
                                requesting_user_id or "", org_id
                            )
                        ]
                    except Exception as accessible_error:
                        log(
                            f"Task {task_id[:8]} fusion accessible-model read failed: "
                            f"{accessible_error}",
                            "WARN",
                        )
                        _fusion_accessible = []

                    async def _fusion_complete(
                        result_text,
                        *,
                        result_structured=None,
                        result_summary=None,
                        validation_tool_counts=None,
                    ):
                        await _finalize_tracked_task_result(
                            task=task,
                            task_id=task_id,
                            agent_type=agent_type,
                            result=result_text,
                            validation_tool_counts=validation_tool_counts or {},
                            selected_model=selected_model,
                            org_id=org_id,
                            requesting_user_id=requesting_user_id,
                            provided_result_structured=result_structured,
                            result_summary_prefix=result_summary,
                        )

                    try:
                        await fusion.run_fusion_dispatch(
                            daemon=self,
                            task=dict(task),
                            fusion_config=fusion_config,
                            agent_type=agent_type,
                            description=description,
                            system_message=system_message,
                            task_mcp_config=task_mcp_config,
                            task_enable_config_discovery=task_enable_config_discovery,
                            hooks=hooks,
                            expected_surface=_expected_surface,
                            selected_model=selected_model,
                            task_reasoning_effort=task_reasoning_effort,
                            org_id=org_id,
                            requesting_user_id=requesting_user_id,
                            accessible_models=_fusion_accessible,
                            audit_base={
                                "organization_id": org_id,
                                "user_id": requesting_user_id,
                                "request_id": request_id,
                                "task_id": task_id,
                                "agent_definition_id": str(agent_data["id"]),
                                "agent_type": agent_type,
                                "skill_names": [s.get("name") for s in skills if s.get("name")],
                                "model": selected_model,
                                "reasoning_effort": task_reasoning_effort,
                            },
                            on_complete=_fusion_complete,
                            on_fail=_fail_owned,
                            on_needs_review=_needs_review_owned,
                        )
                    except Exception as exc:
                        await _fail_owned(task_id, f"Fusion dispatch failed: {exc}")
                    dispatched += 1
                    continue

            # Create sandbox if configured.
            # sandbox-orchestrator manages its own sandbox lifecycle — skip daemon-side
            # creation and instead inject the config so the orchestrator knows what to build.
            if sandbox_config and agent_type == "sandbox-orchestrator":
                import json as _json
                description = (
                    f"{description}\n\n"
                    f"[SANDBOX CONFIG] Provision a sandbox with the following configuration:\n"
                    f"```json\n{_json.dumps(sandbox_config, indent=2, default=str)}\n```"
                )
            elif sandbox_config:
                sandbox_failed_reason = None
                sandbox_failure_meta: dict | None = None
                sandbox_quota_exceeded = False
                try:
                    (
                        sandbox_id,
                        task_sandbox_runtime_config,
                        sandbox_failure_meta,
                        task_sandbox_reused,
                    ) = await self._create_task_sandbox(
                        task_id,
                        sandbox_config,
                        request_id=request_id,
                        requesting_user_id=requesting_user_id,
                        org_id=org_id,
                        sequence_order=int(task.get("sequence_order") or 0),
                        sandbox_template_id=(
                            str(task.get("sandbox_template_id"))
                            if task.get("sandbox_template_id")
                            else None
                        ),
                    )
                    if not sandbox_id:
                        detail = (
                            (sandbox_failure_meta or {}).get("detail")
                            or "Sandbox manager returned no sandbox_id"
                        )
                        if (sandbox_failure_meta or {}).get("stage") == (
                            "sandbox_quota_exceeded"
                        ):
                            # The refusal is already a complete, human message;
                            # do not bury it behind a generic prefix.
                            sandbox_failed_reason = detail
                            sandbox_quota_exceeded = True
                        else:
                            sandbox_failed_reason = (
                                f"Sandbox creation failed: {detail}"
                            )
                    else:
                        # Inject sandbox context into the task description
                        description = (
                            f"{description}\n\n"
                            f"[SANDBOX] This task {'reuses' if task_sandbox_reused else 'runs in'} "
                            f"sandbox {sandbox_id[:12]}. "
                            f"Use the sandbox exec API at POST /api/sandboxes/{sandbox_id}/exec "
                            f"to run commands. Working directory: "
                            f"{sandbox_config.get('working_dir', '/workspace')}"
                        )
                        await RequestAPI.add_event(
                            task_id,
                            "sandbox_reused" if task_sandbox_reused else "sandbox_created",
                            (
                                f"Sandbox {sandbox_id[:12]} reused for task"
                                if task_sandbox_reused
                                else f"Sandbox {sandbox_id[:12]} created for task"
                            ),
                            {
                                "sandbox_id": sandbox_id,
                                "reused": task_sandbox_reused,
                                "image": sandbox_config.get("image"),
                                "repo_url": sandbox_config.get("repo_url"),
                                "branch": sandbox_config.get("branch"),
                                "network_mode": sandbox_config.get("network_mode"),
                                "extra_hosts": sandbox_config.get("extra_hosts") or {},
                                "docker_bind_mounts": sandbox_config.get("docker_bind_mounts") or [],
                            },
                        )
                except Exception as e:
                    log(f"Sandbox creation failed for task {task_id[:8]}: {e}", "WARN")
                    sandbox_failed_reason = f"Sandbox creation failed: {e}"
                    sandbox_failure_meta = {
                        "stage": "sandbox_create_exception",
                        "detail": str(e),
                        "exception_type": type(e).__name__,
                    }

                # If sandbox was required and failed, fail the task — do NOT
                # run it locally. Sandboxes are a security boundary; silent
                # fallback to local execution defeats the purpose.
                if sandbox_failed_reason:
                    if sandbox_quota_exceeded:
                        # Dedicated event and exact reason: the user needs the
                        # numbers and the reset date, not a security wrapper.
                        await RequestAPI.add_event(
                            task_id,
                            "sandbox_quota_exceeded",
                            sandbox_failed_reason,
                            sandbox_failure_meta,
                        )
                        await _fail_owned(task_id, sandbox_failed_reason)
                        dispatched += 1
                        continue
                    event_detail = sandbox_failed_reason
                    if sandbox_failure_meta and sandbox_failure_meta.get("image"):
                        event_detail = (
                            f"{sandbox_failed_reason} "
                            f"[image={sandbox_failure_meta.get('image')!r}, "
                            f"repo_url={sandbox_failure_meta.get('repo_url')!r}, "
                            f"network_mode={sandbox_failure_meta.get('network_mode')!r}]"
                        )
                    await RequestAPI.add_event(
                        task_id,
                        "sandbox_failed",
                        event_detail,
                        sandbox_failure_meta,
                    )
                    await _fail_owned(
                        task_id,
                        f"{sandbox_failed_reason} Task requires sandbox execution for "
                        f"security and will not fall back to local execution.",
                    )
                    dispatched += 1
                    continue

            if (
                sandbox_id
                and task_sandbox_runtime_config
                and task_sandbox_runtime_config.idle_timeout_seconds > 0
            ):
                sandbox_keepalive_task = asyncio.create_task(
                    self._keep_task_sandbox_alive(
                        sandbox_id,
                        task_sandbox_runtime_config.idle_timeout_seconds,
                    ),
                    name=f"task-sandbox-keepalive-{task_id[:8]}",
                )

            session_name = f"{agent_type}-{task_id[:8]}"
            self._active_task_sessions[task_id] = session_name
            try:
                result = await self.run_session(
                    session_name,
                    system_message,
                    f"Execute this task:\n\n{description}",
                    model=selected_model,
                    reasoning_effort=task_reasoning_effort,
                    mcp_config_override=task_mcp_config,
                    enable_config_discovery=task_enable_config_discovery,
                    hooks=hooks,
                    expected_surface=_expected_surface,
                    audit_context={
                        "source": "daemon.task",
                        "organization_id": org_id,
                        "user_id": requesting_user_id,
                        "request_id": request_id,
                        "task_id": task_id,
                        "agent_definition_id": str(agent_data["id"]),
                        "agent_type": agent_type,
                        "backend_id": str(task.get("backend_id") or "") or None,
                        "skill_names": [s.get("name") for s in skills if s.get("name")],
                        "model": selected_model,
                        "reasoning_effort": task_reasoning_effort,
                    },
                )
            except TaskCancelledByUserError:
                # A user asked for this task to stop. Only this task is
                # affected: siblings keep running, the dispatch loop keeps
                # processing the next task, and no error is recorded against
                # the request beyond the cancel itself.
                self._active_task_sessions.pop(task_id, None)
                self._cancelled_sessions.discard(session_name)
                if sandbox_keepalive_task:
                    sandbox_keepalive_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await sandbox_keepalive_task
                if sandbox_id:
                    try:
                        await self._destroy_task_sandbox(sandbox_id)
                    except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
                        log(
                            f"Sandbox cleanup after cancel failed for {sandbox_id[:12]}: {exc}",
                            "WARN",
                        )
                cancelled = await RequestAPI.finalize_requested_cancel(task_id)
                await RequestAPI.add_event(
                    task_id,
                    "cancelled_by_user",
                    "Running session interrupted by a user cancellation request",
                    {"interrupted": True},
                )
                log(
                    f"Tracked task {task_id[:8]} cancelled by user "
                    f"({'finalized' if cancelled else 'already settled'})"
                )
                dispatched += 1
                continue
            except ModelNotAvailableError as exc:
                self._session_terminal_outcomes.pop(session_name, None)
                if sandbox_keepalive_task:
                    sandbox_keepalive_task.cancel()
                log(
                    f"Tracked task {task_id[:8]}: model '{exc.model}' is not available "
                    f"in the runtime — failing task",
                    "WARN",
                )
                await _fail_owned(
                    task_id,
                    f"Model '{exc.model}' is not available in the runtime. "
                    f"Use a different model.",
                )
                await RequestAPI.add_event(
                    task_id,
                    "model_not_available",
                    f"Model '{exc.model}' is not available. "
                    f"Original error: {exc.original_error}",
                )
                dispatched += 1
                continue
            dispatched += 1
            self._active_task_sessions.pop(task_id, None)
            self._cancelled_sessions.discard(session_name)

            # Log MCP memory-tool usage summary as a queryable task event
            mcp_tracker = self._session_mcp_trackers.pop(session_name, [])
            tool_tracker = self._session_tool_trackers.pop(session_name, [])
            operational_tool_tracker = [
                entry for entry in tool_tracker if _is_operational_tool_call(entry)
            ]
            mcp_summary = _build_mcp_tool_summary(mcp_tracker)
            log(f"Task {task_id[:8]} ({agent_type}): {mcp_summary}")

            # Build structured metadata for queryable event
            search_count = sum(
                1 for e in mcp_tracker if e["tool"] in _MEMORY_SEARCH_TOOLS
            )
            capture_count = sum(
                1 for e in mcp_tracker if e["tool"] in _MEMORY_CAPTURE_TOOLS
            )
            tool_counts: dict[str, int] = {}
            for entry in mcp_tracker:
                tool_counts[entry["tool"]] = tool_counts.get(entry["tool"], 0) + 1
            validation_tool_counts: dict[str, int] = {}
            for entry in operational_tool_tracker:
                tool = _normalize_tool_name(entry.get("tool") or entry.get("raw_tool"))
                if tool:
                    validation_tool_counts[tool] = validation_tool_counts.get(tool, 0) + 1
            await RequestAPI.add_event(
                task_id,
                "mcp_tool_usage",
                mcp_summary,
                {
                    "total_calls": len(mcp_tracker),
                    "search_calls": search_count,
                    "capture_calls": capture_count,
                    "tool_counts": tool_counts,
                    "all_tool_counts": validation_tool_counts,
                    "calls": [
                        {"tool": e["tool"], "params": e["params"]}
                        for e in mcp_tracker
                    ],
                },
            )

            requires_operational_tool = (
                not _task_skips_tool_validation(agent_type)
                and _task_requires_mcp_tool_usage(agent_type, title, description)
            )
            required_tools = (
                set()
                if _task_skips_tool_validation(agent_type)
                else _required_task_tool_names(agent_type, title, description)
            )
            missing_required_tools = _missing_required_task_tools(
                required_tools,
                validation_tool_counts,
                has_durable_output=bool(task.get("has_durable_output")),
            )

            # A model may finish a useful investigation yet omit an explicit final
            # tool action. Give it one scoped continuation before escalating to a
            # human rather than discarding the entire task attempt.
            superseded_attempt: SupersededAttempt | None = None
            if (
                (requires_operational_tool and not operational_tool_tracker)
                or missing_required_tools
            ):
                repair_missing_tools = list(missing_required_tools)
                repair_reason = (
                    REASON_MISSING_REQUIRED_TOOLS
                    if repair_missing_tools
                    else REASON_MISSING_OPERATIONAL_TOOL_WORK
                )
                continuation_name = f"{agent_type}-{task_id[:8]}-completion"
                await RequestAPI.add_event(
                    task_id,
                    "tool_requirement_repair",
                    "Required tool work was missed; starting corrective continuation.",
                    {
                        "missing_tools": missing_required_tools,
                        "requires_operational_tool": requires_operational_tool,
                    },
                )
                try:
                    continuation_result = await self.run_session(
                        continuation_name,
                        system_message,
                        _build_missing_tool_continuation_prompt(
                            description=description,
                            prior_result=result or "",
                            missing_tools=missing_required_tools,
                            requires_operational_tool=requires_operational_tool,
                        ),
                        model=selected_model,
                        reasoning_effort=task_reasoning_effort,
                        mcp_config_override=task_mcp_config,
                        enable_config_discovery=task_enable_config_discovery,
                        hooks=hooks,
                        audit_context={
                            "source": "daemon.task_completion_continuation",
                            "organization_id": org_id,
                            "user_id": requesting_user_id,
                            "request_id": request_id,
                            "task_id": task_id,
                            "agent_definition_id": str(agent_data["id"]),
                            "agent_type": agent_type,
                            "backend_id": str(task.get("backend_id") or "") or None,
                            "model": selected_model,
                            "reasoning_effort": task_reasoning_effort,
                        },
                    )
                except ModelNotAvailableError as exc:
                    continuation_result = None
                    await RequestAPI.add_event(
                        task_id,
                        "tool_requirement_repair",
                        f"Corrective continuation could not start: model '{exc.model}' is unavailable.",
                    )

                continuation_mcp_tracker = self._session_mcp_trackers.pop(
                    continuation_name, []
                )
                continuation_tool_tracker = self._session_tool_trackers.pop(
                    continuation_name, []
                )
                mcp_tracker.extend(continuation_mcp_tracker)
                tool_tracker.extend(continuation_tool_tracker)
                operational_tool_tracker = [
                    entry for entry in tool_tracker if _is_operational_tool_call(entry)
                ]
                validation_tool_counts = {}
                for entry in operational_tool_tracker:
                    tool = _normalize_tool_name(entry.get("tool") or entry.get("raw_tool"))
                    if tool:
                        validation_tool_counts[tool] = validation_tool_counts.get(tool, 0) + 1
                if continuation_mcp_tracker:
                    await RequestAPI.add_event(
                        task_id,
                        "mcp_tool_usage",
                        f"Corrective continuation: {_build_mcp_tool_summary(continuation_mcp_tracker)}",
                        {
                            "attempt": "completion_continuation",
                            "calls": [
                                {"tool": entry["tool"], "params": entry["params"]}
                                for entry in continuation_mcp_tracker
                            ],
                        },
                    )
                if continuation_result:
                    if not (result or "").strip():
                        # The first attempt produced no text, so there is
                        # nothing to supersede: never claim a supersession or
                        # lead the final text with a separator.
                        result = continuation_result
                    else:
                        provisional = SupersededAttempt(
                            text=result or "",
                            attempt=1,
                            total_attempts=2,
                            reason=repair_reason,
                            missing_tools=tuple(repair_missing_tools),
                        )
                        # Preserve the replaced text durably BEFORE the final
                        # result is written, so a reader can always retrieve it.
                        superseded_event = await record_superseded_attempt(
                            provisional,
                            list_events=lambda: RequestAPI.get_task_events(task_id),
                            add_event=lambda event_type, detail, metadata: (
                                RequestAPI.add_event(task_id, event_type, detail, metadata)
                            ),
                        )
                        if superseded_event is not None:
                            superseded_attempt = provisional.with_event(
                                str(superseded_event.get("id") or "") or None
                            )
                            # `result` now carries the final attempt only; the
                            # provenance header is added at persistence time.
                            result = continuation_result
                        else:
                            # The durable event could not be written. Dropping
                            # the first attempt here would lose the only copy of
                            # text that never reached the database, so degrade
                            # to the old concatenation and say so loudly.
                            log(
                                f"Task {task_id[:8]}: could not persist superseded "
                                "attempt text; keeping both attempts in result",
                                "ERROR",
                            )
                            result = (
                                f"{(result or '').rstrip()}\n\n"
                                f"--- Completion continuation ---\n\n{continuation_result}"
                            )

                missing_required_tools = _missing_required_task_tools(
                    required_tools,
                    validation_tool_counts,
                    has_durable_output=bool(task.get("has_durable_output")),
                )

            # Process and destroy sandbox after task completes
            if sandbox_id:
                try:
                    if task_sandbox_runtime_config and task_sandbox_runtime_config.output_mode:
                        from lucent.sandbox.manager import get_sandbox_manager

                        manager = get_sandbox_manager()
                        output_result = await manager.process_output(
                            sandbox_id=sandbox_id,
                            task_id=task_id,
                            task_description=description,
                            config=task_sandbox_runtime_config,
                            request_api=RequestAPI,
                            memory_api=MemoryAPI,
                            log=log,
                        )
                        if output_result:
                            await RequestAPI.add_event(
                                task_id,
                                "sandbox_output_processed",
                                output_result.detail,
                                {"mode": output_result.mode, **(output_result.metadata or {})},
                            )
                    retain_sandbox = (
                        bool(task_sandbox_runtime_config and task_sandbox_runtime_config.reuse_within_request)
                        and bool(request_id)
                        and await self._request_has_later_reusable_sandbox_task(
                            request_id,
                            task_id,
                            int(task.get("sequence_order") or 0),
                            org_id=str(task.get("organization_id") or "") or None,
                        )
                    )
                    if retain_sandbox:
                        await RequestAPI.add_event(
                            task_id,
                            "sandbox_retained",
                            f"Sandbox {sandbox_id[:12]} retained for a later request task",
                            {"sandbox_id": sandbox_id, "request_id": request_id},
                        )
                    else:
                        await self._destroy_task_sandbox(sandbox_id)
                        await RequestAPI.add_event(
                            task_id,
                            "sandbox_destroyed",
                            f"Sandbox {sandbox_id[:12]} destroyed after task completion",
                        )
                except Exception as e:
                    log(f"Sandbox cleanup failed for {sandbox_id[:12]}: {e}", "WARN")
            if sandbox_keepalive_task:
                sandbox_keepalive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sandbox_keepalive_task

            terminal_outcome = self._session_terminal_outcomes.pop(session_name, None)
            interruption_reason = None
            if not terminal_outcome or not terminal_outcome.get("completed"):
                interruption_reason = str(
                    (terminal_outcome or {}).get("error")
                    or "Provider did not report session completion"
                )
            if interruption_reason:
                attempt = int(claimed.get("claim_version") or task.get("claim_version") or 1)
                await RequestAPI.add_event(
                    task_id,
                    "session_interrupted",
                    f"Provider session ended without a completion response: {interruption_reason}",
                    {
                        "attempt": attempt,
                        "model": selected_model,
                        "reason": interruption_reason,
                    },
                )
                if attempt == 1:
                    released = await _release_owned(task_id)
                    if released:
                        await RequestAPI.add_event(
                            task_id,
                            "session_requeued",
                            "Interrupted first attempt requeued for automatic resume.",
                            {"attempt": attempt, "reason": interruption_reason},
                        )
                    else:
                        await _needs_review_owned(task_id, interruption_reason, result=result)
                else:
                    await _needs_review_owned(task_id, interruption_reason, result=result)
                dispatched += 1
                continue

            if requires_operational_tool and not operational_tool_tracker:
                reason = (
                    f"{agent_type} task completed without any operational tool calls. "
                    "Tool-dependent tasks must perform real tool operations, not "
                    "narrate intended changes."
                )
                log(f"Tracked task {task_id[:8]} failed: {reason}", "WARN")
                await RequestAPI.add_event(
                    task_id,
                    "missing_required_tool_usage",
                    reason,
                    {"agent_type": agent_type, "model": selected_model},
                )
                await _needs_review_owned(
                    task_id,
                    reason,
                    result=apply_superseded_header(result, superseded_attempt),
                    result_summary=(
                        build_terminal_summary(superseded_attempt, succeeded=False)
                        if superseded_attempt is not None
                        else None
                    ),
                )
                await RequestAPI.add_event(
                    task_id,
                    "manual_review_required",
                    "Corrective continuation did not perform the required tool work.",
                )
                continue

            if missing_required_tools:
                reason = (
                    "Task instructions required tool call(s) "
                    f"{', '.join(missing_required_tools)}, but the session did not call them. "
                    "Do not satisfy explicit durable-deliverable instructions with "
                    "narrative text or temporary filesystem writes."
                )
                log(f"Tracked task {task_id[:8]} failed: {reason}", "WARN")
                await RequestAPI.add_event(
                    task_id,
                    "missing_specific_tool_usage",
                    reason,
                    {
                        "agent_type": agent_type,
                        "model": selected_model,
                        "missing_tools": missing_required_tools,
                        "tool_counts": validation_tool_counts,
                    },
                )
                await _needs_review_owned(
                    task_id,
                    reason,
                    result=apply_superseded_header(result, superseded_attempt),
                    result_summary=(
                        build_terminal_summary(superseded_attempt, succeeded=False)
                        if superseded_attempt is not None
                        else None
                    ),
                )
                await RequestAPI.add_event(
                    task_id,
                    "manual_review_required",
                    "Corrective continuation did not satisfy the required tool call.",
                    {"missing_tools": missing_required_tools},
                )
                continue

            # Validate → contract-process → complete/fail (shared tail; the
            # fusion branch finalizes its winner through the same helper).
            await _finalize_tracked_task_result(
                task=task,
                task_id=task_id,
                agent_type=agent_type,
                result=result,
                validation_tool_counts=validation_tool_counts,
                selected_model=selected_model,
                org_id=org_id,
                requesting_user_id=requesting_user_id,
                superseded=superseded_attempt,
                terminal_summary=(
                    build_terminal_summary(
                        superseded_attempt,
                        succeeded=True,
                        satisfied_tools=sorted(
                            tool
                            for tool in required_tools
                            if validation_tool_counts.get(tool)
                        ),
                    )
                    if superseded_attempt is not None
                    else None
                ),
            )

    # Maximum time to wait for in-flight sessions during graceful drain (seconds)
    DRAIN_TIMEOUT = SESSION_TOTAL_TIMEOUT + 60  # session timeout + buffer

    # --- Main Loops ---

    async def run_forever(self):
        """Run enabled daemon loops concurrently.

                The daemon has three core loops:
          - dispatcher:  event-driven task execution (PG LISTEN + polling)
          - scheduler:   fires due schedules (system + user-defined)
                    - decomposition: immediately turns new requests into tasks

        Cognitive planning, memory maintenance, and learning extraction
        are all system schedules — they flow through the scheduler and
        dispatcher like any other task.
        """
        await self.start()
        if DAEMON_SOURCE_RELOAD_ENABLED:
            self._source_mtimes = self._snapshot_source_files()

        log(f"Daemon roles enabled: {', '.join(sorted(self.roles))}")

        try:
            loops = self._build_loops()

            if len(loops) <= 1:
                log("No roles enabled — nothing to do", "ERROR")
                return

            # Wait for any loop to exit (shouldn't happen unless shutdown/reload)
            done, pending = await asyncio.wait(loops, return_when=asyncio.FIRST_COMPLETED)

            # Cancel remaining loops
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        except asyncio.CancelledError:
            log("Main run loop cancelled", "DEBUG")
        finally:
            await self.stop()

    def _build_loops(self) -> list[asyncio.Task]:
        """Create the task loops enabled by this instance's roles.

        Factored out of :meth:`run_forever` so the loop set can be asserted in
        tests without running anything. The always-on process supervises and
        schedules; only a spawned worker dispatches and idle-exits.
        """
        loops: list[asyncio.Task] = [
            asyncio.create_task(self._heartbeat_loop(), name="heartbeat")
        ]

        if self.SCHEDULER_ROLE in self.roles:
            loops.append(asyncio.create_task(self._scheduler_loop(), name="scheduler"))
            loops.append(
                asyncio.create_task(
                    self._decomposition_loop(), name="request-decomposition"
                )
            )
        if self.CONTROLLER_ROLE in self.roles:
            loops.append(
                asyncio.create_task(self._supervisor_loop(), name="worker-supervisor")
            )
        if self.DISPATCHER_ROLE in self.roles:
            loops.append(asyncio.create_task(self._dispatch_loop(), name="dispatch"))
            if DAEMON_WORKER:
                # Exactly a worker: it dispatches for one org and exits once idle
                # (unless it is holding the org's warm floor). A hand-run
                # in-process dispatcher is not a worker and keeps running.
                loops.append(
                    asyncio.create_task(self._idle_exit_loop(), name="worker-idle-exit")
                )

        if DAEMON_SOURCE_RELOAD_ENABLED:
            loops.append(
                asyncio.create_task(self._reload_watcher(), name="reload-watcher")
            )
        else:
            log("Daemon source reload disabled by runtime setting")

        return loops

    async def run_once(self, task: str | None = None):
        """Run a single cycle or specific sub-agent task, then exit.

        In single-cycle mode: runs cognitive planning, fires due schedules,
        and dispatches any pending tasks — then exits.
        """
        await self.start()
        try:
            if task:
                try:
                    system_message = await build_subagent_prompt(task, f"Execute a {task} task.")
                except AgentNotFoundError as exc:
                    log(str(exc), "ERROR")
                    return
                await self.run_session(
                    f"{task}-manual",
                    system_message,
                    (
                        f"Run a {task} session. Search memories "
                        f"for context, do your work, save results."
                    ),
                )
            else:
                # Full single cycle: cognitive → schedule → dispatch
                await self.run_cognitive_cycle()
                await self._check_due_schedules()
                await self._dispatch_tracked_tasks()
        finally:
            await self.stop()


# ============================================================================
# Entry Point
# ============================================================================


def main():
    """Entry point for the daemon."""
    import argparse

    # Initialize structured logging before anything else
    global _logger
    _logger = _configure_daemon_logging()

    parser = argparse.ArgumentParser(description="Lucent Daemon — Cognitive Architecture")
    parser.add_argument("--once", action="store_true", help="Run one cognitive cycle and exit")
    parser.add_argument(
        "--task",
        type=str,
        help=(
            "Run a specific sub-agent (research, code, memory, reflection, documentation, planning)"
        ),
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=DAEMON_INTERVAL_MINUTES,
        help="Minutes between cognitive cycles",
    )
    parser.add_argument(
        "--roles",
        type=str,
        default=None,
        help=(
            "Comma-separated roles to enable: scheduler, controller, dispatcher "
            "(or 'all' = scheduler+controller). Overrides LUCENT_DAEMON_ROLES env var."
        ),
    )
    args = parser.parse_args()

    daemon = LucentDaemon()

    # Override roles from CLI if provided
    if args.roles:
        daemon.roles = daemon._parse_roles(args.roles)

    if args.once or args.task:
        asyncio.run(daemon.run_once(args.task))
    else:
        asyncio.run(daemon.run_forever())


if __name__ == "__main__":
    main()
