"""MCP tools for request tracking and task queue operations."""

import json
import logging
import os
import re
from typing import Annotated, Any
from uuid import UUID

import httpx
from mcp.server import MCPServer as FastMCP
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BeforeValidator

from lucent.auth import get_current_api_key_info
from lucent.constants import (
    DECOMPOSITION_MODE_AUTHOR,
    DECOMPOSITION_MODE_PLANNER,
    VALID_DECOMPOSITION_MODES,
)
from lucent.db.requests import RequestRepository
from lucent.llm.context import get_llm_context
from lucent.tools.annotations import CREATE_ONLY, MUTATING, READ_ONLY
from lucent.tools.memories import _get_current_user_context

logger = logging.getLogger(__name__)

_HANDOFF_REFERENCE_TYPES = {
    "request",
    "task",
    "task_output",
    "user_file",
    "memory",
    "workflow",
    "schedule_run",
    "llm_session",
    "url",
    "other",
}


async def _get_request_repository() -> RequestRepository:
    """Get or create a RequestRepository instance."""
    from lucent.db import init_db

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL environment variable is required")
    pool = await init_db(database_url)
    return RequestRepository(pool)


async def _get_pool():
    """Get the database connection pool."""
    from lucent.db import init_db

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL environment variable is required")
    return await init_db(database_url)


def _coerce_event_metadata(metadata: Any) -> dict:
    """Normalize a task_events.metadata value (dict or JSON string) into a dict.

    Mirrors RequestRepository._coerce_metadata (lucent/db/requests.py). Historical
    rows written via json.dumps() pre-encoding were stored as JSONB strings, which
    asyncpg decodes back to str — dict() on that string iterates characters and
    raises ValueError, so decode defensively when we get a str.
    """
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            return {}
    return metadata if isinstance(metadata, dict) else {}


def _request_visibility_args(
    user_id: UUID | None,
    role: str | None,
    memory_scope: str | None,
) -> dict[str, Any]:
    """Scope human request-list tools while preserving daemon operational reads."""
    if user_id is None:
        return {}
    if role == "daemon" and memory_scope != "user":
        return {}
    return {
        "requester_user_id": str(user_id),
        "include_system": role in {"admin", "owner"} and memory_scope != "user",
    }


def _can_access_sandbox(
    sandbox: dict[str, Any] | None,
    *,
    user_id: UUID | None,
    role: str | None,
    memory_scope: str | None,
) -> bool:
    """Whether this caller may act on a sandbox record.

    Sandboxes are owner-scoped. A scoped (task) session may only reach a sandbox
    it created — without this, any task in the org could exec into any other
    task's sandbox given its id. Org admins and owners keep org-wide access,
    matching the rest of the tool surface. An ownerless record is refused for a
    scoped session rather than assumed safe.
    """
    if sandbox is None:
        return False
    if role in {"admin", "owner"} and memory_scope is None:
        return True
    owner = sandbox.get("created_by")
    return owner is not None and user_id is not None and str(owner) == str(user_id)


def _can_mutate_request(
    request: dict[str, Any],
    user_id: UUID | None,
    role: str | None,
    memory_scope: str | None = None,
) -> bool:
    if user_id is not None and str(request.get("created_by")) == str(user_id):
        return True
    # Org-wide mutation authority belongs to a genuinely daemon-wide key.
    # A user-scoped key is owned by the daemon account (role == "daemon") but
    # acts as the scoped user, so the account role alone must not widen it.
    return memory_scope != "user" and role in {"admin", "owner", "daemon"}


async def _get_mutable_request(
    repo: RequestRepository,
    request_id: str,
    *,
    user_id: UUID | None,
    org_id: UUID | None,
    role: str | None,
    memory_scope: str | None,
) -> dict[str, Any] | None:
    if user_id is None or org_id is None:
        return None
    request = await repo.get_request(
        request_id,
        str(org_id),
        **_request_visibility_args(user_id, role, memory_scope),
    )
    if not request or not _can_mutate_request(
        request, user_id, role, memory_scope
    ):
        return None
    return request


async def _get_mutable_task(
    repo: RequestRepository,
    task_id: str,
    *,
    user_id: UUID | None,
    org_id: UUID | None,
    role: str | None,
    memory_scope: str | None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if org_id is None:
        return None
    task = await repo.get_task(task_id, org_id=str(org_id))
    if not task:
        return None
    request = await _get_mutable_request(
        repo,
        str(task["request_id"]),
        user_id=user_id,
        org_id=org_id,
        role=role,
        memory_scope=memory_scope,
    )
    return (task, request) if request else None


def _valid_uuid(value: str | UUID | None) -> str | None:
    if value in (None, ""):
        return None
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


def _require_uuid_argument(name: str, value: str | UUID | None) -> str:
    """Return a caller-supplied id as a UUID string, or raise ToolError.

    Passing the raw argument into ``UUID()`` inside the repository raises a
    bare ``ValueError("badly formed hexadecimal UUID string")``. That is an
    *unexpected* exception to the MCP SDK, which sanitizes it to
    ``Error executing tool <name>`` — the caller learns neither which
    argument was wrong nor what it sent. Raising ``ToolError`` keeps the
    failure anticipated, so the message survives with the argument name, the
    offending value, and the rule it broke.
    """
    if value in (None, ""):
        raise ToolError(
            f"{name} is required and must be a UUID; got {value!r} (empty). "
            "Pass the id exactly as it was returned by Lucent (36-character "
            "form), not a display label, slug, or truncated prefix."
        )
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        raise ToolError(
            f"{name} must be a UUID; got {value!r}, which is not a valid "
            "UUID. The value is echoed exactly as received, so a truncated "
            "or invented id is visible here. Ids are 36 characters with "
            "hyphens, e.g. 6f1c2a9e-... ; re-read the id from the record "
            "that owns it."
        ) from None


# Keys the daemon mints to run one task. Their names are written by the
# controller and verified server-side, so the task id in the name is trusted
# even though the MCP caller is remote.
_REMOTE_SESSION_KEY_RE = re.compile(
    r"^remote-engine-([0-9a-fA-F-]{36})-[0-9a-fA-F]+$"
)
_SCRIPT_TOOL_KEY_RE = re.compile(
    r"^script-tool-([0-9a-fA-F-]{36})-[0-9a-fA-F]+$"
)
# Locally dispatched task sessions instead carry the task id in the
# ``X-Lucent-Task-Id`` lineage header. Only this key shape may rely on it —
# a plain user key or a remote-agent key must not be able to name someone
# else's task through a header it controls.
_DAEMON_DISPATCH_KEY_RE = re.compile(
    r"^scoped-(?:user|org_shared_only)-[0-9A-Za-z]+-[0-9a-fA-F]+$"
)


def _session_bound_task_id(user_role: str | None) -> str | None:
    """The one task this MCP session is executing, if it is bound to one.

    Only daemon-owned keys establish a binding, and only in two shapes:

    * a task-bound key (``remote-engine-{task_id}-...`` or
      ``script-tool-{task_id}-...``), whose id was written by the controller
      and is verified server-side;
    * a locally dispatched ``scoped-...`` key, where the daemon stamps
      ``X-Lucent-Task-Id`` into the task's own MCP config.

    Returns None for callers with no trusted task binding (chat, plain user
    keys, other daemon keys such as remote-agent).
    """
    if user_role != "daemon":
        return None
    key_info = get_current_api_key_info() or {}
    name = key_info.get("name")
    if not isinstance(name, str):
        return None
    for pattern in (_REMOTE_SESSION_KEY_RE, _SCRIPT_TOOL_KEY_RE):
        match = pattern.match(name)
        if match:
            return str(UUID(match.group(1)))
    if not _DAEMON_DISPATCH_KEY_RE.match(name):
        return None
    raw_task_id = get_llm_context().get("task_id")
    try:
        return str(UUID(str(raw_task_id))) if raw_task_id else None
    except (TypeError, ValueError):
        return None


def _task_id_rejection_message(received: str, kind: str | None) -> str:
    """Explain a rejected caller-supplied task id without widening access.

    ``kind`` is what the id actually names in the caller's organization
    (from ``RequestRepository.classify_identifier``), so a wrong identifier
    type and an id that names nothing get different, actionable messages.
    """
    if kind == "request":
        described = "a request id, not a task id"
    elif kind == "memory":
        described = "a memory id, not a task id"
    elif kind == "event":
        described = "a task event id, not a task id"
    elif kind == "task":
        described = "a different task's id, which this session cannot log events on"
    else:
        described = "not any task, request, memory, or event id in this organization"
    return (
        f"task_id {received} is {described}. Pass the id of the task this "
        "session is executing — the id shown in your dispatch context."
    )


async def _resolve_caller_task(
    repo: RequestRepository,
    task_id: str | UUID | None,
    *,
    user_id: UUID | None,
    org_id: UUID | None,
    user_role: str | None,
    memory_scope: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve the task a tool call acts on, without widening access.

    The single rule shared by every tool that writes to a task timeline or
    task output. An explicit id always wins and is validated exactly as
    before; when it is omitted, a dispatched session falls back to the one
    task it is bound to. Both paths then pass through the same ownership
    check, and the fallback can never substitute a different task for an
    explicit one — a foreign explicit id is rejected even when the session is
    bound to some other task.

    Returns ``(task_id, task)``. ``task_id`` is None when there is no id to
    try (no explicit id and no session binding); ``task`` is None when the
    resolved id names no task this caller may write to.
    """
    if task_id not in (None, ""):
        # Validate before the repository turns it into a bare ValueError.
        resolved = _require_uuid_argument("task_id", task_id)
    else:
        resolved = _session_bound_task_id(user_role)
        if not resolved:
            return None, None

    task = await repo.get_task_for_requester(
        resolved,
        str(org_id),
        **_request_visibility_args(user_id, user_role, memory_scope),
    )
    if not task:
        # A dispatched task session is bound to exactly one task. That task's
        # request can be daemon-owned (a scheduled pass scoped to this user),
        # which the user-scoped request-visibility rule hides, so accept the
        # session's own task — confirmed inside this org, and only when the
        # resolved id is that exact task.
        if _session_bound_task_id(user_role) == resolved:
            task = await repo.get_task(resolved, org_id=str(org_id))
    return resolved, task


def _reference_key(ref: dict[str, Any]) -> str:
    ref_type = str(ref.get("reference_type") or ref.get("type") or "other")
    ref_id = ref.get("reference_id") or ref.get("id")
    url = str(ref.get("url") or "").strip()
    label = str(ref.get("label") or ref.get("title") or "").strip()
    if ref_id:
        return f"{ref_type}:{ref_id}"
    if url:
        return f"url:{url}"
    return f"{ref_type}:label:{label}"


def _append_unique_reference(
    refs: list[dict[str, Any]],
    ref: dict[str, Any],
    seen: set[str],
) -> None:
    key = _reference_key(ref)
    if key in seen:
        return
    seen.add(key)
    refs.append(ref)


async def _handoff_lineage_references(
    pool,
    *,
    org_id: str,
    user_id: str,
) -> list[dict[str, Any]]:
    """Build request/task/workflow references from trusted MCP request context."""
    try:
        from lucent.llm.context import get_llm_context
    except Exception:
        return []

    context = get_llm_context()
    request_id = _valid_uuid(context.get("request_id"))
    task_id = _valid_uuid(context.get("task_id"))
    schedule_run_id = _valid_uuid(context.get("schedule_run_id"))
    if not any((request_id, task_id, schedule_run_id)):
        return []

    task: dict[str, Any] | None = None
    request: dict[str, Any] | None = None
    workflow: dict[str, Any] | None = None

    from lucent.db.requests import RequestRepository
    from lucent.db.schedules import ScheduleRepository

    request_repo = RequestRepository(pool)
    schedule_repo = ScheduleRepository(pool)
    if task_id:
        task = await request_repo.get_task_summary(task_id, org_id)
        if task:
            request_id = request_id or task.get("request_id")
    if request_id:
        request = await request_repo.get_request(request_id, org_id)
    if schedule_run_id:
        workflow = await schedule_repo.get_latest_run(
            org_id=org_id,
            schedule_run_id=schedule_run_id,
            user_id=user_id,
        )
    elif request_id:
        workflow = await schedule_repo.get_latest_run(
            org_id=org_id,
            request_id=request_id,
            user_id=user_id,
        )

    refs: list[dict[str, Any]] = []
    if workflow and workflow.get("workflow_id"):
        refs.append(
            {
                "reference_type": "workflow",
                "reference_id": workflow["workflow_id"],
                "label": f"Workflow: {workflow.get('workflow_title') or 'Untitled workflow'}",
                "url": f"/workflows/{workflow['workflow_id']}",
                "metadata": {
                    "source": "llm_context",
                    "request_id": request_id,
                    "schedule_run_id": workflow.get("schedule_run_id"),
                },
            }
        )
        refs.append(
            {
                "reference_type": "schedule_run",
                "reference_id": workflow.get("schedule_run_id"),
                "label": "Workflow run",
                "metadata": {
                    "source": "llm_context",
                    "workflow_id": workflow["workflow_id"],
                    "request_id": request_id,
                },
            }
        )
    if request and request.get("id"):
        refs.append(
            {
                "reference_type": "request",
                "reference_id": request["id"],
                "label": f"Request: {request.get('title') or 'Untitled request'}",
                "url": f"/activity/{request['id']}",
                "metadata": {
                    "source": "llm_context",
                    "task_id": task_id,
                    "schedule_run_id": workflow.get("schedule_run_id") if workflow else None,
                },
            }
        )
    if task and task.get("id"):
        task_url = (
            f"/activity/{task['request_id']}#task-{task['id']}"
            if task.get("request_id")
            else None
        )
        refs.append(
            {
                "reference_type": "task",
                "reference_id": task["id"],
                "label": f"Task: {task.get('title') or 'Untitled task'}",
                "url": task_url,
                "metadata": {
                    "source": "llm_context",
                    "request_id": task.get("request_id"),
                    "agent_type": task.get("agent_type"),
                    "model": task.get("model"),
                    "reasoning_effort": task.get("reasoning_effort"),
                },
            }
        )
    return refs


async def _enriched_handoff_references(
    pool,
    *,
    org_id: str,
    references: list[dict] | None,
    user_id: str,
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in await _handoff_lineage_references(
        pool, org_id=org_id, user_id=user_id
    ):
        if ref.get("reference_type") == "schedule_run" and not ref.get("reference_id"):
            continue
        _append_unique_reference(enriched, ref, seen)
    for ref in references or []:
        ref_type = (
            str(ref.get("reference_type") or ref.get("type") or "other").strip().lower()
        )
        if ref_type not in _HANDOFF_REFERENCE_TYPES:
            metadata = (
                dict(ref.get("metadata") or {})
                if isinstance(ref.get("metadata"), dict)
                else {}
            )
            metadata.setdefault("original_reference_type", ref_type)
            ref = {
                **ref,
                "reference_type": "other",
                "label": ref.get("label") or ref.get("title") or ref_type,
                "metadata": metadata,
            }
        _append_unique_reference(enriched, ref, seen)
    return enriched


async def _record_handoff_task_output(
    *,
    interaction: dict[str, Any],
    org_id: str,
    created_by: str,
) -> None:
    """Record a created handoff as its producing task's output artifact.

    A handoff is the deliverable of a delivery-shaped task, so it belongs on
    the request page next to other outputs. Best effort by design: the
    interaction is already durable, and a failure to record this secondary
    row must never fail the handoff. ``create_task_output`` dedupes ``handoff``
    outputs on task + interaction identity, so a repeated ``send_handoff`` for
    the same interaction and an explicit ``record_task_output`` for it both
    collapse to one row.
    """
    task_id = _valid_uuid(get_llm_context().get("task_id"))
    if not task_id:
        return
    interaction_id = str(interaction["id"])
    try:
        repo = await _get_request_repository()
        await repo.create_task_output(
            task_id=task_id,
            org_id=org_id,
            created_by=created_by,
            output={
                "output_type": "handoff",
                "title": interaction["title"],
                "url": f"/handoffs/{interaction_id}",
                "external_id": interaction_id,
                "metadata": {
                    "source": "handoff",
                    "interaction_id": interaction_id,
                },
                "is_primary": True,
            },
        )
    except Exception:
        logger.warning(
            "Failed to record handoff %s as an output of task %s",
            interaction_id,
            task_id,
            exc_info=True,
        )


async def _create_handoff_interaction_response(
    *,
    title: str,
    body: str,
    interaction_type: str = "handoff",
    requires_response: bool = False,
    response_prompt: str = "",
    references: list[dict] | None = None,
    metadata: dict | None = None,
    dedupe_key: str = "",
    user_id: str = "",
    source: str = "daemon",
) -> str:
    """Create a user handoff and return the JSON MCP-tool response."""
    current_user_id, org_id, user_role, memory_scope, memory_scope_user_id = (
        await _get_current_user_context()
    )
    if not current_user_id:
        return json.dumps({"error": "Authentication required"})
    if not org_id:
        return json.dumps({"error": "No organization context"})
    target_user_id = user_id or str(current_user_id)
    if (
        user_role == "daemon"
        and memory_scope != "user"
        and str(target_user_id) == str(current_user_id)
    ):
        return json.dumps(
            {
                "error": (
                    "send_handoff requires a user-scoped MCP key or explicit "
                    "human target; refusing to create a daemon-owned Handoff"
                )
            }
        )
    if memory_scope == "user" and memory_scope_user_id is not None:
        if target_user_id and str(target_user_id) != str(memory_scope_user_id):
            return json.dumps({"error": "API key is scoped to a different user"})
        target_user_id = str(memory_scope_user_id)
    elif user_id and user_role not in ("admin", "owner", "daemon"):
        if str(user_id) != str(current_user_id):
            return json.dumps({"error": "Only admins/owners can target another user"})

    from lucent.db.user_interactions import UserInteractionRepository

    pool = await _get_pool()
    repo = UserInteractionRepository(pool)
    enriched_references = await _enriched_handoff_references(
        pool,
        org_id=str(org_id),
        references=references,
        user_id=str(target_user_id),
    )
    try:
        interaction = await repo.create_interaction(
            org_id=str(org_id),
            user_id=target_user_id,
            created_by=str(current_user_id),
            title=title,
            body=body,
            source=source,
            interaction_type=interaction_type,
            requires_response=requires_response,
            response_prompt=response_prompt or None,
            metadata=metadata or {},
            references=enriched_references,
            dedupe_key=dedupe_key or None,
        )
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    await _record_handoff_task_output(
        interaction=interaction,
        org_id=str(org_id),
        created_by=str(current_user_id),
    )

    return json.dumps(
        {
            "id": str(interaction["id"]),
            "title": interaction["title"],
            "status": interaction["status"],
            "interaction_type": interaction["interaction_type"],
            "requires_response": interaction["requires_response"],
            "deduplicated": bool(interaction.get("deduplicated")),
            "url": f"/handoffs/{interaction['id']}",
            "reference_count": interaction.get("reference_count", 0),
            "message_count": interaction.get("message_count", 0),
        },
        default=str,
    )


async def _memory_access_service(*, is_admin: bool = False, organization_id: str | None = None):
    from lucent.db import MemoryRepository
    from lucent.integrations.github_repo_access_service import GitHubRepoAccessService
    from lucent.services.memory_access_service import MemoryAccessService

    pool = await _get_pool()
    return MemoryAccessService(
        MemoryRepository(pool),
        GitHubRepoAccessService(pool),
        organization_id=organization_id,
        is_admin=is_admin,
    )


async def _get_accessible_memory(
    memory_id: str,
    *,
    user_id: UUID,
    org_id: UUID,
    memory_scope: str | None,
    is_admin: bool = False,
) -> dict | None:
    try:
        memory_uuid = UUID(str(memory_id))
    except ValueError:
        return None
    access = await _memory_access_service(is_admin=is_admin, organization_id=org_id)
    memory = await access.get_accessible(
        memory_uuid,
        user_id,
        org_id,
        memory_scope=memory_scope,
        is_admin=is_admin,
    )
    if not memory or memory.get("_access_denied"):
        return None
    return memory


async def _load_task_authoring_context(*, org_id: str, user_id: str) -> dict:
    """Load the shared lookups a batch of task specs needs.

    A chat-authored plan can carry several tasks, so the expensive
    clearance-scoped lookups (agents, models, sandbox templates) are resolved
    once instead of once per task.
    """
    from lucent.db import get_pool
    from lucent.db.definitions import (
        DefinitionRepository,
        get_authorized_definitions_pool,
    )
    from lucent.settings import sandboxes_enabled

    pool = await get_pool()
    agent_pool = await get_authorized_definitions_pool(
        pool, {"id": str(user_id), "organization_id": str(org_id)}
    )
    agents = (
        await DefinitionRepository(agent_pool).list_agents_accessible_by(
            str(user_id), str(org_id), status="active", limit=200
        )
    )["items"]
    return {
        "pool": pool,
        "agent_names": {a["name"] for a in agents},
        "user_id": str(user_id),
        "org_id": str(org_id),
        "sandboxes_enabled": sandboxes_enabled(organization_id=org_id),
        "_model_repo": None,
        "_template_repo": None,
    }


async def _authoring_models(ctx: dict):
    """Return ``(model_repo, decision_capable)`` for this authoring context."""
    if ctx.get("_model_repo") is None:
        from lucent.db.models import ModelRepository, get_authorized_models_pool

        model_pool = await get_authorized_models_pool(
            ctx["pool"],
            {"id": ctx["user_id"], "organization_id": ctx["org_id"]},
        )
        ctx["_model_repo"] = ModelRepository(model_pool)
    return ctx["_model_repo"]


async def _authoring_templates(ctx: dict):
    """Return the clearance-scoped sandbox template repository."""
    if ctx.get("_template_repo") is None:
        from lucent.db.sandbox_template import (
            SandboxTemplateRepository,
            get_authorized_templates_pool,
        )

        tpl_pool = await get_authorized_templates_pool(
            ctx["pool"],
            {"id": ctx["user_id"], "organization_id": ctx["org_id"]},
        )
        ctx["_template_repo"] = SandboxTemplateRepository(tpl_pool)
    return ctx["_template_repo"]


def _iso_or_none(value: Any) -> str | None:
    """Render a datetime/str timestamp as an ISO string, or None."""
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _remote_capabilities(capabilities: Any) -> dict:
    """Normalize a ``remote_instances.capabilities`` value into a dict.

    asyncpg hands JSONB back as a JSON string in this deployment, so every
    reader has to decode it. Returning a str to a task author would be worse
    than useless — it looks like data and answers nothing.
    """
    if isinstance(capabilities, str):
        try:
            capabilities = json.loads(capabilities)
        except (TypeError, ValueError):
            return {}
    return capabilities if isinstance(capabilities, dict) else {}


def _remote_executor(capabilities: Any) -> str | None:
    """Extract the executor a remote last reported, if any."""
    executor = _remote_capabilities(capabilities).get("executor")
    return str(executor) if executor else None


def _remote_description_contract(capabilities: Any) -> str:
    """Tell a task author how to write a description this remote can execute.

    The executor determines the contract, and getting it wrong is not a
    cosmetic failure: a `shell` remote will refuse a prose description, so the
    task fails after dispatch. Stating the contract up front is cheaper than
    discovering it from a failed task.
    """
    caps = _remote_capabilities(capabilities)
    executor = str(caps.get("executor") or "").lower()
    executors = caps.get("executors")
    engine_ready = (
        executor == "engine"
        or (isinstance(executors, list) and "engine" in executors)
    )

    if executor == "engine":
        return (
            "This remote runs a full agent session on its own machine: it "
            "executes the task as a model-driven agent with tool access, so "
            "write the description as a normal work request, NOT as a shell "
            "script. Set executor='engine' on the task so the controller "
            "composes the session."
        )
    if executor == "shell":
        contract = (
            "This remote runs shell commands taken from fenced code blocks in "
            "the task description. Tag the fence sh, bash, shell, zsh, or "
            "console. A description with no fenced block executes nothing."
        )
    elif executor == "command":
        argv = caps.get("command")
        detail = (
            f" It runs {argv!r} (argv)." if isinstance(argv, list) and argv else ""
        )
        contract = (
            "This remote runs one fixed configured command, passing the task "
            f"text on stdin.{detail} Write the description as instructions for "
            "that program, not as a shell script."
        )
    elif executor == "noop":
        contract = (
            "This remote is a connectivity smoke test: it echoes the task back "
            "and runs nothing."
        )
    else:
        contract = (
            "This remote has not reported its executor yet, so its command "
            "contract is unknown. If the work is specific, check with the operator "
            "or use a host you know runs the `shell` executor."
        )
    if engine_ready:
        contract += (
            " This remote can ALSO run a full agent session (executor='engine'), "
            "which needs a backend_id and model on the task."
        )
    return contract


async def _resolve_remote_target(
    ctx: dict, remote_target_id: str, *, label: str = "remote_target_id"
) -> tuple[dict | None, str | None]:
    """Resolve and validate a remote pin for task authoring.

    Remote targeting is a real execution choice, so a bad pin must fail at
    authoring time. Silently dropping it would leave the task unpinned, which
    means a local daemon claims work the caller explicitly routed to another
    machine — the opposite of what was asked for.

    Returns ``(remote, error)``. ``remote`` is the resolved row so callers can
    echo the name back to the model.
    """
    from lucent.db.remotes import RemoteRepository

    try:
        remote = await RemoteRepository(ctx["pool"]).require_active(
            str(remote_target_id), str(ctx["org_id"])
        )
    except Exception as exc:  # noqa: BLE001 — surfaced to the model verbatim
        return None, f"Invalid {label}: {exc}"
    if not remote:
        listed = await RemoteRepository(ctx["pool"]).list(str(ctx["org_id"]))
        available = [
            {"id": str(r["id"]), "name": r["name"], "status": r["status"]}
            for r in listed
        ]
        return None, (
            f"{label} {remote_target_id} does not reference an active remote "
            f"instance in this organization. Call list_remotes to discover "
            f"ids. Available: {available or 'none registered'}"
        )
    return remote, None


async def _prepare_task_spec(
    spec: Any,
    *,
    index: int,
    ctx: dict,
    request_model: str | None = None,
    request_backend_id: str | None = None,
    request_remote_target_id: str | None = None,
) -> tuple[dict | None, str | None]:
    """Validate one task-plan entry and normalize it for insertion.

    Returns ``(prepared_spec, error)``. A non-None error means nothing was
    written — the caller refuses the whole request. The field set mirrors
    ``create_task`` so a plan entry and a standalone task are the same thing.
    """
    if not isinstance(spec, dict):
        return None, "must be an object"

    from lucent.db.requests import validate_decision_config, validate_fusion_config
    from lucent.llm.model_auto import is_auto_model, split_auto_sentinel
    from lucent.model_registry import (
        validate_decision_model,
        validate_model,
        validate_reasoning_effort,
    )
    from lucent.settings import (
        auto_selection_enabled,
        fusion_best_of_n_enabled,
        fusion_max_candidates,
        fusion_synthesis_enabled,
    )
    from lucent.task_kinds import (
        UnknownTaskKindError,
        resolve_task_kind,
        validate_task_kind_payload,
    )

    title = str(spec.get("title") or "").strip()
    if not title:
        return None, "title is required"

    agent_type = str(spec.get("agent_type") or "code")
    model = spec.get("model") or None
    reasoning_effort = spec.get("reasoning_effort") or None
    sequence_order = int(spec.get("sequence_order") or 0)
    task_kind = spec.get("task_kind") or None
    execution_config = spec.get("execution_config")
    decision_config = spec.get("decision_config")
    fusion_config = spec.get("fusion_config")
    output_contract = spec.get("output_contract")
    sandbox_template_id = spec.get("sandbox_template_id") or None
    sandbox_overrides = spec.get("sandbox_overrides")
    backend_id = spec.get("backend_id") or None

    if sequence_order < 0:
        return None, "sequence_order must be >= 0"

    try:
        resolved_kind = resolve_task_kind(
            kind=task_kind,
            agent_type=agent_type,
            decision_config=decision_config,
            fusion_config=fusion_config,
        )
    except UnknownTaskKindError as exc:
        return None, str(exc)

    if execution_config is not None and (
        decision_config is not None or fusion_config is not None
    ):
        return None, "Provide execution_config or the legacy decision_config/fusion_config, not both"
    if resolved_kind == "agent" and (
        decision_config is not None or fusion_config is not None
    ):
        return None, "decision_config/fusion_config require their matching task kind"
    effective_config = execution_config
    if effective_config is None:
        if resolved_kind == "decision":
            effective_config = decision_config
        elif resolved_kind == "fusion":
            effective_config = fusion_config
    # --- Remote placement inheritance ------------------------------------
    # A remote pin authored on the request applies to every agent entry that
    # does not name its own. Such a task must run a real agent session on the
    # remote, so an entry that names no execution at all gets the engine
    # executor supplied — the same config `create_task` would have demanded.
    # Decision and script kinds never run on a remote (they resolve their own
    # placement), so they are left alone rather than rejected.
    remote_target_id = spec.get("remote_target_id") or None
    inherited_remote = False
    if not remote_target_id and resolved_kind == "agent":
        remote_target_id = request_remote_target_id or None
        inherited_remote = bool(remote_target_id)
    if inherited_remote and effective_config is None:
        effective_config = {"executor": "engine"}
    try:
        validate_task_kind_payload(resolved_kind, effective_config)
    except ValueError as exc:
        return None, str(exc)
    if execution_config is not None:
        if resolved_kind == "decision" and decision_config is None:
            decision_config = execution_config
        elif resolved_kind == "fusion" and fusion_config is None:
            fusion_config = execution_config

    if (sandbox_template_id or sandbox_overrides) and not ctx["sandboxes_enabled"]:
        return None, "Sandboxes are disabled for this organization by the features.sandboxes_enabled setting"

    if sandbox_template_id or sandbox_overrides:
        # Authoring-time entitlement gate, mirroring the API route: dispatch
        # (daemon/sandbox/lifecycle._create_task_sandbox) remains the binding
        # enforcement, this just fails fast with the capability named.
        from lucent.services.entitlements import (
            CAPABILITY_SANDBOXES,
            capability_gate_message,
        )

        gate_error = await capability_gate_message(ctx["org_id"], CAPABILITY_SANDBOXES)
        if gate_error:
            return None, gate_error

    # --- Remote targeting (Agent Control Protocol) ----------------------
    # A remote runs the task in its own environment, so a sandbox on the same
    # task would be silently ignored. Reject the combination rather than
    # pretending both apply.
    remote_name: str | None = None
    if remote_target_id:
        if sandbox_template_id or sandbox_overrides:
            return None, (
                "remote_target_id cannot be combined with sandbox_template_id "
                "or sandbox_overrides — a remote executes the task in its own "
                "environment"
            )
        if resolved_kind != "agent":
            return None, (
                f"remote_target_id applies to agent tasks only; this entry is "
                f"a {resolved_kind!r} task"
            )
        remote, remote_error = await _resolve_remote_target(
            ctx, str(remote_target_id)
        )
        if remote_error:
            return None, remote_error
        remote_name = remote["name"]

        # A remote can run a model-driven agent session, but only if it
        # advertised that executor. Check at authoring time: a task that gets
        # pinned and then fails after dispatch costs a full round trip.
        requested_executor = ""
        if isinstance(effective_config, dict):
            requested_executor = str(
                effective_config.get("executor") or ""
            ).strip().lower()
        if requested_executor in {"engine", "agent"}:
            caps = _remote_capabilities(remote.get("capabilities"))
            advertised = caps.get("executors")
            can_engine = str(caps.get("executor") or "").lower() == "engine" or (
                isinstance(advertised, list) and "engine" in advertised
            )
            if not can_engine:
                return None, (
                    f"Remote '{remote_name}' has not reported that it can run an "
                    f"agent session (executor={caps.get('executor')!r}, "
                    f"executors={advertised!r}). Run an updated remote agent with "
                    "the 'engine' executor, or write the work as a fenced shell "
                    "block."
                )
            # The request-level pin counts here: an inherited remote has no
            # entry-level backend_id/model, and refusing it would make the
            # inherited placement unusable.
            if not (
                backend_id or model or request_backend_id or request_model
            ):
                return None, (
                    "A remote engine session needs an explicit backend_id (see "
                    "list_engines) and usually a model."
                )
    elif isinstance(effective_config, dict) and str(
        effective_config.get("executor") or ""
    ).strip().lower() in {"engine", "agent"}:
        return None, (
            "execution_config.executor='engine' only applies to a task pinned to "
            "a remote via remote_target_id."
        )

    # --- Decision steps -------------------------------------------------
    if resolved_kind == "decision":
        try:
            validate_decision_config(decision_config)
        except ValueError as exc:
            return None, str(exc)
        if not decision_config:
            return None, "agent_type 'decision-step' requires decision_config"
        if agent_type != "decision-step":
            return None, "decision_config requires agent_type 'decision-step'"
        if output_contract:
            return None, (
                "A decision-step task carries its own question schema — "
                "output_contract cannot be combined with decision_config"
            )
        if backend_id:
            return None, "decision-step tasks run on the decision API and do not use backend_id"
        if decision_config.get("model") and model:
            return None, (
                "Set the decision model either via decision_config.model or the "
                "task's model field, not both"
            )
        decision_model = model or decision_config.get("model") or ""
        if is_auto_model(decision_model):
            return None, 'Model "auto" applies to chat tasks — decision-step tasks name a decision model directly'
        if decision_model:
            error = validate_decision_model(decision_model)
            if error:
                return None, error
            if not await (await _authoring_models(ctx)).get_usable_model(decision_model):
                return None, "decision model is not available to this user"
        else:
            from lucent.db.models import decision_models_available_for_user

            available = await decision_models_available_for_user(
                ctx["pool"], user_id=ctx["user_id"], org_id=ctx["org_id"]
            )
            if not available:
                return None, (
                    "No enabled decision-class model is available to this user. "
                    "Add and grant a decision model before creating decision steps."
                )

    # --- Fusion ---------------------------------------------------------
    if resolved_kind == "fusion":
        if decision_config:
            return None, "Provide either fusion_config or decision_config, not both"
        try:
            validate_fusion_config(
                fusion_config,
                max_candidates=fusion_max_candidates(organization_id=ctx["org_id"]),
                best_of_n_enabled=fusion_best_of_n_enabled(organization_id=ctx["org_id"]),
                synthesis_enabled=fusion_synthesis_enabled(organization_id=ctx["org_id"]),
            )
        except ValueError as exc:
            return None, str(exc)
        if agent_type == "decision-step":
            return None, (
                "fusion_config requires a chat agent — decision-step tasks are "
                "executed by the decision model directly"
            )
        model_repo = await _authoring_models(ctx)
        chat_specs: list[tuple[str, str]] = []
        for candidate_model in (fusion_config.get("candidates") or {}).get("models") or []:
            chat_specs.append((f"fusion candidate '{candidate_model}'", candidate_model))
        synthesis_model = (fusion_config.get("synthesis") or {}).get("model")
        if synthesis_model:
            chat_specs.append(("fusion synthesis", synthesis_model))
        refine_model = (fusion_config.get("refine") or {}).get("model")
        if refine_model:
            chat_specs.append(("fusion refine", refine_model))
        for label, fusion_chat_model in chat_specs:
            error = validate_model(fusion_chat_model, require_tools=True)
            if error:
                return None, f"{label}: {error}"
            if not await model_repo.get_usable_model(fusion_chat_model):
                return None, f"{label} model is not available to this user"
        arbiter_model = (fusion_config.get("arbiter") or {}).get("model") or None
        if arbiter_model:
            arbiter_error = validate_decision_model(arbiter_model)
            if arbiter_error:
                return None, f"fusion arbiter: {arbiter_error}"
            if not await model_repo.get_usable_model(arbiter_model):
                return None, "fusion arbiter model is not available to this user"

    # --- Chat model -----------------------------------------------------
    if model and not decision_config:
        is_auto, auto_error = split_auto_sentinel(
            model,
            enabled=auto_selection_enabled(organization_id=ctx["org_id"]),
        )
        if auto_error:
            return None, auto_error
        if is_auto and agent_type == "decision-step":
            return None, 'Model "auto" applies to chat tasks — decision-step tasks name a decision model directly'
        if not is_auto:
            error = validate_model(model, require_tools=True)
            if error:
                return None, error
            if not await (await _authoring_models(ctx)).get_usable_model(model):
                return None, "Model is not available to this user"
            effort_error = validate_reasoning_effort(model, reasoning_effort)
            if effort_error:
                return None, effort_error
    elif reasoning_effort:
        return None, "reasoning_effort requires model"

    # --- Agent definition ----------------------------------------------
    # A script task runs a program directly; there is no agent definition to
    # resolve (its sandbox template is the only execution dependency).
    if resolved_kind != "script" and agent_type not in ctx["agent_names"]:
        available = sorted(ctx["agent_names"]) if ctx["agent_names"] else "none — approve definitions first"
        return None, (
            f"No approved agent definition for '{agent_type}'. Create and approve "
            f"one at /definitions before assigning tasks. Available agents: {available}"
        )

    # --- Sandbox template -----------------------------------------------
    sandbox_config: dict | None = None
    resolved_template: dict | None = None
    if sandbox_template_id:
        tpl_repo = await _authoring_templates(ctx)
        try:
            tpl = await tpl_repo.get_usable_template(sandbox_template_id)
        except Exception as exc:  # noqa: BLE001 — surfaced to the model verbatim
            return None, f"Invalid sandbox_template_id: {exc}"
        if not tpl:
            return None, (
                f"Sandbox template {sandbox_template_id} not found or not "
                "cleared for this user. Call list_sandbox_templates to discover IDs."
            )
        if tpl.get("status") != "approved":
            return None, (
                f"Sandbox template '{tpl.get('name')}' has status "
                f"{tpl.get('status')!r} — only 'approved' templates may be "
                "referenced by tasks."
            )
        sandbox_config = tpl_repo.to_sandbox_config(tpl)
        resolved_template = tpl

        # An approved allowlist template can still name an image that cannot
        # enforce it. Catch that when the task is authored so the error lands
        # with whoever is scheduling the work, not in a cron dispatch at 5:30am.
        from lucent.sandbox.models import check_allowlist_image

        allowlist_error = check_allowlist_image(
            str(sandbox_config.get("image") or ""),
            str(sandbox_config.get("network_mode") or ""),
            sandbox_config.get("allowed_hosts") or [],
            setup_commands=sandbox_config.get("setup_commands") or [],
        )
        if allowlist_error:
            return None, (
                f"Sandbox template {tpl.get('name')!r} cannot enforce its "
                f"network allowlist: {allowlist_error}"
            )

        allowed_overrides = {
            "repo_url",
            "branch",
            "timeout_seconds",
            "output_mode",
            "commit_approved",
            "reuse_within_request",
        }
        if sandbox_overrides:
            bad = set(sandbox_overrides) - allowed_overrides
            if bad:
                return None, (
                    f"sandbox_overrides may only set {sorted(allowed_overrides)}; "
                    f"rejected keys: {sorted(bad)}"
                )
            for key, value in sandbox_overrides.items():
                sandbox_config[key] = value
            sandbox_config["_template_overrides"] = dict(sandbox_overrides)
    elif sandbox_overrides:
        return None, "sandbox_overrides requires sandbox_template_id"

    # --- Script tasks ---------------------------------------------------
    # A script must name an approved template (enforced here and again in the
    # repository), and a git source is checked against that template's network
    # allowlist so the failure names the host at authoring time.
    if resolved_kind == "script":
        from lucent.script_tasks import validate_script_task

        try:
            validate_script_task(
                config=effective_config,
                sandbox_template_id=sandbox_template_id,
                sandbox_config=sandbox_config,
                template_config=resolved_template,
            )
        except ValueError as exc:
            return None, str(exc)

    # --- Backend pin ----------------------------------------------------
    effective_backend = backend_id or request_backend_id
    if backend_id:
        from lucent.llm.backend_selection import validate_backend_selection

        backend_error = await validate_backend_selection(
            ctx["pool"],
            backend_id,
            org_id=ctx["org_id"],
            model_id=model or request_model,
        )
        if backend_error:
            return None, backend_error

    prepared = {
        "title": title,
        "description": str(spec.get("description") or ""),
        "agent_type": agent_type,
        "agent_definition_id": spec.get("agent_definition_id") or None,
        "sequence_order": sequence_order,
        "model": model,
        "reasoning_effort": reasoning_effort,
        "sandbox_template_id": sandbox_template_id,
        "sandbox_config": sandbox_config,
        "requesting_user_id": spec.get("requesting_user_id") or None,
        "output_contract": output_contract,
        "task_kind": resolved_kind,
        # The repository mirrors the generic payload onto the legacy columns;
        # pass only the generic form so the two can never disagree.
        "execution_config": effective_config,
        "decision_config": None,
        "fusion_config": None,
        "backend_id": effective_backend,
        "remote_target_id": str(remote_target_id) if remote_target_id else None,
        "remote_name": remote_name,
    }
    if "parent_task_index" in spec:
        prepared["parent_task_index"] = spec.get("parent_task_index")
    return prepared, None


# ── get_request_details payload bound ───────────────────────────────────────
# The MCP *client* transport frames a tool result as one SSE event and aborts
# any event larger than its default limit (1 MiB) before the caller can parse
# it — ``SSE stream failed: Server-sent event exceeded the 1048576 byte
# limit`` (mcp/client/streamable_http.py, DEFAULT_MAX_SSE_EVENT_SIZE, enforced
# by httpx2/_sse.py). The server applies no cap, so a response that cannot be
# delivered is a server defect. A request's detail payload carries every
# task's full ``result`` text, and each task is serialized twice (once in
# ``tasks`` and once in the ``task_tree`` built from the same dicts), so a
# request with a few dozen completed tasks has no deliverable detail response
# at all. Only the per-task output text is bounded: status, placement, the
# event timeline, memory links and the review count are always preserved.
DETAIL_FRAME_LIMIT_BYTES = 1_048_576
# Target comfortably under the hard frame limit, leaving room for the JSON-RPC
# envelope and SSE framing overhead.
_DETAIL_RESPONSE_BUDGET_BYTES = 900_000
# Total characters of ``result`` text returned when no task is named for full
# output. Distributed evenly across tasks that have output, so a normal
# request (a handful of tasks) is returned intact while a large one stays
# transportable.
_RESULT_EXCERPT_POOL_CHARS = 50_000
# Never hand back an excerpt so short it reads as "no output".
_MIN_RESULT_EXCERPT_CHARS = 200
# Total characters of full ``result`` text a caller may request for named
# tasks in one call. Each task's full output is available, but one call must
# stay transportable, so a caller asks for the tasks it actually needs.
_FULL_RESULT_TOTAL_BUDGET_CHARS = 300_000


def _detail_json_default(obj: Any) -> str:
    """JSON default for request-detail serialization (types the DB returns)."""
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    return str(obj)


def _detail_serialized_size(payload: Any) -> int:
    """UTF-8 byte length of the exact serialization the tool returns."""
    return len(
        json.dumps(payload, default=_detail_json_default).encode("utf-8")
    )


def _result_full_fetch_hint(request_id: str, task_id: str) -> str:
    """The exact call that returns this one task's untruncated result."""
    return (
        f'get_request_details(request_id="{request_id}", '
        f'full_result_task_ids=["{task_id}"])'
    )


def _apply_result_excerpts(
    tasks: list[dict[str, Any]],
    originals: dict[str, str],
    caps: dict[str, int],
    *,
    request_id: str,
) -> None:
    """Truncate each task's ``result`` to its cap, recording what was elided.

    Every reduction is machine-readable: a truncated task keeps
    ``result_truncated``/``result_bytes`` (original size)/``result_chars``/
    ``result_excerpt_chars`` and a ``result_full_fetch`` call that returns it
    in full. A cap of 0 removes the field entirely and sets ``result_omitted``.
    """
    for task in tasks:
        task_id = str(task.get("id"))
        original = originals.get(task_id)
        if not original:
            continue
        # Always truncate from the original, never from a prior excerpt.
        cap = caps.get(task_id, 0)
        if cap >= len(original):
            task["result"] = original
            task.pop("result_truncated", None)
            task.pop("result_omitted", None)
            continue
        task["result_truncated"] = True
        task["result_bytes"] = len(original.encode("utf-8"))
        task["result_chars"] = len(original)
        task["result_excerpt_chars"] = cap
        task["result_full_fetch"] = _result_full_fetch_hint(request_id, task_id)
        if cap <= 0:
            task.pop("result", None)
            task["result_omitted"] = True
        else:
            task["result"] = original[:cap]
            task.pop("result_omitted", None)


def _bound_request_detail(
    req: dict[str, Any],
    *,
    full_task_ids: set[str] | None = None,
    budget: int = _DETAIL_RESPONSE_BUDGET_BYTES,
) -> dict[str, Any]:
    """Bound a request-detail payload to one transportable SSE frame.

    Reductions are staged and every one is reported: per-task result excerpts
    first, then progressively shorter excerpts, then event ``detail`` text
    (the timeline's structure — type, timestamp, metadata — is kept). A
    payload that cannot be bounded inside one frame raises ``ToolError``
    naming the measured size rather than returning a dead transport.
    """
    full_task_ids = {str(t) for t in (full_task_ids or ())}
    tasks = req.get("tasks") or []
    request_id = str(req.get("id") or "")
    originals: dict[str, str] = {
        str(task.get("id")): task["result"]
        for task in tasks
        if isinstance(task.get("result"), str) and task["result"]
    }

    requested_full = {tid: originals[tid] for tid in full_task_ids if tid in originals}
    requested_full_bytes = sum(len(v.encode("utf-8")) for v in requested_full.values())
    if requested_full_bytes > _FULL_RESULT_TOTAL_BUDGET_CHARS:
        sizes = sorted(
            ((len(v.encode("utf-8")), tid) for tid, v in requested_full.items()),
            reverse=True,
        )
        detail = ", ".join(f"{tid}={n} bytes" for n, tid in sizes[:5])
        raise ToolError(
            "full_result_task_ids exceeds the per-call full-output budget: "
            f"requested {requested_full_bytes} bytes across "
            f"{len(requested_full)} task(s), budget is "
            f"{_FULL_RESULT_TOTAL_BUDGET_CHARS} bytes ({detail}). "
            "Request fewer tasks — one call per task that actually needs its "
            "full output — or omit full_result_task_ids and read each task's "
            "result_truncated excerpt instead."
        )

    excerpt_ids = [tid for tid in originals if tid not in requested_full]
    caps: dict[str, int] = {
        tid: len(originals[tid]) for tid in requested_full
    }
    total_chars = sum(len(originals[tid]) for tid in excerpt_ids)
    if total_chars <= _RESULT_EXCERPT_POOL_CHARS:
        # Small request: nothing to elide, so the payload shape is unchanged.
        caps.update({tid: len(originals[tid]) for tid in excerpt_ids})
    else:
        per_task = max(
            _MIN_RESULT_EXCERPT_CHARS,
            _RESULT_EXCERPT_POOL_CHARS // max(len(excerpt_ids), 1),
        )
        caps.update({tid: per_task for tid in excerpt_ids})

    _apply_result_excerpts(tasks, originals, caps, request_id=request_id)
    if _detail_serialized_size(req) <= budget:
        return _summarize_bounded_results(req, originals, tasks, request_id)

    # Stage 2 — halve the excerpts until the payload fits (or reach the floor).
    excerpt_caps = {tid: caps.get(tid, len(originals[tid])) for tid in excerpt_ids}
    for _ in range(8):
        excerpt_caps = {
            tid: max(0, cap // 2) if cap > _MIN_RESULT_EXCERPT_CHARS else cap
            for tid, cap in excerpt_caps.items()
        }
        caps.update(excerpt_caps)
        _apply_result_excerpts(tasks, originals, caps, request_id=request_id)
        if _detail_serialized_size(req) <= budget:
            return _summarize_bounded_results(req, originals, tasks, request_id)

    # Stage 3 — omit result text entirely; the tree and events still describe
    # what the tasks were and did.
    caps.update({tid: 0 for tid in excerpt_ids})
    _apply_result_excerpts(tasks, originals, caps, request_id=request_id)
    if _detail_serialized_size(req) <= budget:
        return _summarize_bounded_results(req, originals, tasks, request_id)

    # Stage 4 — shed the event timeline's free text but keep every event row
    # (type, timestamp, metadata), which is what the timeline is read for.
    elided_events = 0
    for task in tasks:
        for event in task.get("events") or []:
            if isinstance(event, dict) and event.get("detail"):
                event["detail_elided"] = True
                event.pop("detail", None)
                elided_events += 1
    if elided_events:
        req["events_detail_elided"] = elided_events
    if _detail_serialized_size(req) <= budget:
        return _summarize_bounded_results(req, originals, tasks, request_id)

    size = _detail_serialized_size(req)
    if requested_full:
        raise ToolError(
            f"Request detail cannot fit one transport frame: {size} bytes for "
            f"{len(tasks)} task(s), budget {budget} bytes (hard frame limit "
            f"{DETAIL_FRAME_LIMIT_BYTES}), even after removing event detail. "
            f"Full output was requested for {len(requested_full)} task(s) "
            f"({requested_full_bytes} bytes); the rest is the task tree, "
            "events, memory links and metadata, which are always complete. "
            "Request full output for fewer tasks — one call per task whose "
            'output you actually need — and omit full_result_task_ids to read '
            "bounded excerpts for the others. This is a server-side bound, "
            "not a transport failure."
        )
    raise ToolError(
        "Request detail exceeds the transport budget even with task output "
        f"and event detail removed: {size} bytes for {len(tasks)} task(s), "
        f"budget {budget} bytes (hard frame limit "
        f"{DETAIL_FRAME_LIMIT_BYTES}). The bulk is in task/event structural "
        "fields, not output text. This is a server-side bound, not a "
        "transport failure — report it rather than retrying."
    )


def _summarize_bounded_results(
    req: dict[str, Any],
    originals: dict[str, str],
    tasks: list[dict[str, Any]],
    request_id: str,
) -> dict[str, Any]:
    """Add request-level markers when any task's output text was elided."""
    truncated_ids = [
        str(task.get("id"))
        for task in tasks
        if task.get("result_truncated")
    ]
    if not truncated_ids:
        return req
    original_bytes = sum(len(text.encode("utf-8")) for text in originals.values())
    returned_bytes = sum(
        len(task["result"].encode("utf-8"))
        for task in tasks
        if isinstance(task.get("result"), str)
    )
    req["result_text_bounded"] = True
    req["result_bytes_original"] = original_bytes
    req["result_bytes_returned"] = returned_bytes
    req["result_truncated_task_ids"] = truncated_ids
    req["results_note"] = (
        f"{len(truncated_ids)} task result(s) were elided "
        f"({original_bytes - returned_bytes} bytes removed) so this response "
        "fits one transport frame. Each elided task carries result_truncated, "
        "result_bytes, result_chars and a result_full_fetch call. To read one "
        "task's output in full, call "
        f'get_request_details(request_id="{request_id}", '
        "full_result_task_ids=[<task id>]). Status, placement, the event "
        "timeline, memory links and review count are always complete."
    )
    return req


def _coerce_json_argument(value: Any, field: str) -> Any:
    """Decode a structured argument that arrived as JSON text.

    MCP clients sometimes serialize a structured argument (a task plan, a
    config object) as its JSON string. Both spellings describe the same call,
    so a string is decoded here and anything else is handed to pydantic's
    normal validation unchanged. A malformed string raises with the received
    text echoed, so the caller sees exactly what was rejected instead of a
    generic type error.
    """
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{field} must be a valid JSON string; received {value!r} "
            f"({exc.msg} at position {exc.pos})"
        ) from exc


def _coerce_task_plan_argument(value: Any) -> Any:
    """Decode ``task_plan`` and each entry's ``execution_config`` from JSON text."""
    plan = _coerce_json_argument(value, "task_plan")
    if not isinstance(plan, list):
        return plan
    normalized: list[Any] = []
    for entry in plan:
        if isinstance(entry, dict) and isinstance(entry.get("execution_config"), str):
            entry = {
                **entry,
                "execution_config": _coerce_json_argument(
                    entry["execution_config"], "execution_config"
                ),
            }
        normalized.append(entry)
    return normalized


def register_request_tools(mcp: FastMCP) -> None:
    """Register request tracking tools with the MCP server."""

    @mcp.tool(
        annotations=CREATE_ONLY,
        description="""Create a tracked request \u2014 a top-level work item
that will be broken into tasks.

Use this when you identify new work to do (during cognitive cycles, from user messages, etc.).
The request will appear in the Requests UI and can be broken into tasks.

GOAL-DRIVEN REQUESTS — strongly preferred path:
When the request advances a specific goal milestone, pass goal_id and
goal_milestone_index together. The system will:
  - validate the goal is active and the named milestone is currently 'active'
  - reject duplicates that target the same (goal, milestone) pair
  - automatically mark the milestone 'completed' on the goal memory when
    the request finishes
This is the canonical way to advance plannable work returned by
list_planning_targets.

CONTEXT MEMORIES (memory_ids):
memory_ids attaches arbitrary supporting memories (technical/experience/etc.)
to the request as context. Use this for "validate that this technical memory
is still correct" or "summarize all April experiences" — situations where
the request needs context but isn't advancing a goal milestone. Goals can
also be passed via memory_ids for back-compat, but new code should use
goal_id/goal_milestone_index.

DECOMPOSITION OWNERSHIP — read this before choosing the breakdown path:
A request is decomposed by exactly one authority. `decomposition_mode`
records which one:
  - 'planner' (default) — the daemon's background composer turns the request
    into tasks. Use this when you are handing off work whose shape you do not
    know, or when the request should be planned from the request text alone.
  - 'author' — YOU own the breakdown. The background composer will never add
    tasks to this request, so the plan you write is the plan that runs.

Two ways to author tasks, and which to use is a hard rule:
  - More than one task → pass `task_plan` here. The request and every task are
    created in one transaction: either the whole plan lands or nothing does.
    This also guarantees the composer never races you to a second breakdown.
  - Exactly one task, added to an existing request later → call `create_task`.

Writing a task_plan for work a person asked for in this conversation is the
normal path. It is what keeps the request's stated asks from drifting away
from what actually gets scheduled. Each entry accepts the same fields as
`create_task` (`title`, `description`, `agent_type`, `sequence_order`,
`model`, `reasoning_effort`, `sandbox_template_id`,
`sandbox_overrides`, `output_contract`, `task_kind`, `execution_config`,
`decision_config`, `fusion_config`, `backend_id`, `remote_target_id`) plus
`parent_task_index` (0-based position of the parent inside this same plan) for
sub-tasks. Every entry is validated before the request is written.

REMOTE PLACEMENT: an entry may carry `remote_target_id` to run that task on a
registered remote instead of locally, and `remote_target_id` on the request
itself pins every agent entry that does not name its own (an inherited pin also
supplies `execution_config={'executor': 'engine'}`, so the task runs a real
agent session on the remote rather than in the local executor). A request-level
pin requires a `task_plan`. Call `list_remotes` first, use only an
`active` remote's id, and write the description to match that remote's
`description_contract` — a remote running the `shell` executor only executes
fenced sh/bash/shell/zsh/console code blocks. `remote_target_id` cannot be
combined with `sandbox_template_id` or `sandbox_overrides`.

WHAT HAPPENS AFTER YOU CREATE THIS: the request does not disappear. The daemon
executes it, and results are pushed back into the conversation that created it:
a report card is appended to the transcript when a task or the request settles,
and when the conversation is idle a reply turn is generated so the person is
told without asking. Every later turn also carries a `--- DELEGATED WORK ---`
block describing this request and its live task state. So: do not tell the
person you cannot know what happened to work you started, and do not poll for
status — the answer arrives on its own.

    Args:
    title: Short descriptive title (e.g. "Improve search performance")
    description: Detailed description of what needs to be done
    source: Where this request came from — 'cognitive', 'user', 'api', 'daemon', or 'schedule'
    dependency_policy: 'strict' (default) blocks later tasks when a predecessor fails;
        'permissive' allows continuation past failed/cancelled predecessors.
    goal_id: Memory ID of the goal this request advances (structured field).
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    goal_milestone_index: 1-based index into the goal's metadata.milestones array.
        Required when the goal has milestones. The named milestone must be
        currently 'active' or the request is refused.
    memory_ids: Optional list of {"id": "<memory-uuid>", "relation": "context"}
        for additional context memories (NOT for goals — use goal_id).
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    target_repo: Optional repository this request targets (owner/repo format).
    target_paths: Optional list of specific directories or files this request targets.
    backend_id: Optional coding-engine backend pin (from list_engines). The
        daemon inherits it for every task it creates for this request unless a
        task overrides it. Required to run a local Ollama model on Claude
        Code/Codex/Copilot — a model name alone resolves to LangChain.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    requested_model: Optional model the daemon should run for this request
        (usually one of the backend's models). Inherited by tasks that do not
        name a model.
    remote_target_id: Optional remote instance id (from list_remotes). Pins
        every agent task in `task_plan` that does not set its own
        `remote_target_id` to run on that remote as an engine session; requires
        `task_plan`. Omit to run the work locally.
    decomposition_mode: 'planner' (daemon decomposes) or 'author' (you
        decompose). Omit to let `task_plan` decide: a non-empty task_plan
        makes this request author-owned automatically.
    task_plan: Optional list of task objects created atomically with the
        request. Passing this sets decomposition_mode='author'.

Returns: JSON with the created request including its ID. When a task_plan was
given the result also carries `task_ids` and `tasks_created`. If the system
refused, returns status='skipped' with reason and a note explaining what to
do."""
    )
    async def create_request(
        title: str,
        description: str = "",
        source: str = "cognitive",
        dependency_policy: str = "strict",
        goal_id: str = "",
        goal_milestone_index: int | None = None,
        memory_ids: list[dict] | None = None,
        target_repo: str = "",
        target_paths: list[str] | None = None,
        backend_id: str | None = None,
        requested_model: str | None = None,
        remote_target_id: str | None = None,
        decomposition_mode: str = "",
        task_plan: Annotated[
            list[dict] | None, BeforeValidator(_coerce_task_plan_argument)
        ] = None,
    ) -> str:
        user_id, org_id, _, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        if decomposition_mode and decomposition_mode not in VALID_DECOMPOSITION_MODES:
            valid = ", ".join(sorted(VALID_DECOMPOSITION_MODES))
            return json.dumps(
                {
                    "error": (
                        f"Invalid decomposition_mode '{decomposition_mode}'. "
                        f"Must be one of: {valid}."
                    )
                }
            )
        if task_plan and decomposition_mode == DECOMPOSITION_MODE_PLANNER:
            return json.dumps(
                {
                    "error": (
                        "task_plan always makes this request author-owned. "
                        "Drop decomposition_mode='planner' or drop task_plan."
                    )
                }
            )
        if decomposition_mode == DECOMPOSITION_MODE_AUTHOR and not task_plan:
            return json.dumps(
                {
                    "error": (
                        "decomposition_mode='author' means you own the "
                        "breakdown, so it requires task_plan with at least "
                        "one task. Use decomposition_mode='planner' to leave "
                        "decomposition to the daemon."
                    )
                }
            )

        if backend_id:
            from lucent.llm.backend_selection import validate_request_execution_pin

            backend_error = await validate_request_execution_pin(
                await _get_pool(),
                backend_id,
                requested_model,
                org_id=str(org_id),
            )
            if backend_error:
                return json.dumps({"error": backend_error})

        # A remote pin is only carried by authored tasks. Letting the planner
        # decompose with a pin set would drop it silently and run the work in
        # the local executor — exactly the failure this pin exists to prevent.
        if remote_target_id and not task_plan:
            return json.dumps(
                {
                    "error": (
                        "remote_target_id requires a task_plan: a planner "
                        "decomposition has nowhere to carry the pin, so the "
                        "tasks would run locally. Author the task plan, or "
                        "drop remote_target_id to run the work locally."
                    )
                }
            )

        # Every task in the plan is validated before anything is written, so a
        # bad spec can never leave a half-authored request behind.
        prepared_specs: list[dict] = []
        if task_plan:
            if not isinstance(task_plan, list):
                return json.dumps({"error": "task_plan must be a list of task objects"})
            authoring_ctx = await _load_task_authoring_context(
                org_id=str(org_id), user_id=str(user_id)
            )
            for index, spec in enumerate(task_plan):
                prepared, error = await _prepare_task_spec(
                    spec,
                    index=index,
                    ctx=authoring_ctx,
                    request_model=requested_model,
                    request_backend_id=backend_id,
                    request_remote_target_id=remote_target_id,
                )
                if error:
                    return json.dumps({"error": f"task_plan[{index}]: {error}"})
                prepared_specs.append(prepared)

        repo = await _get_request_repository()
        llm_context = get_llm_context()
        authored_session_id = llm_context.get("session_id")

        if prepared_specs:
            try:
                req = await repo.create_request_with_tasks(
                    org_id=str(org_id),
                    title=title,
                    task_specs=prepared_specs,
                    description=description,
                    source=source,
                    created_by=str(user_id) if user_id else None,
                    dependency_policy=dependency_policy,
                    memory_ids=memory_ids,
                    target_repo=target_repo or None,
                    target_paths=target_paths,
                    force_pending_approval=(memory_scope == "user"),
                    goal_id=goal_id or None,
                    goal_milestone_index=goal_milestone_index,
                    backend_id=backend_id,
                    requested_model=requested_model,
                    authored_by_llm_session_id=authored_session_id,
                )
            except ValueError as exc:
                return json.dumps({"error": str(exc)})
        else:
            req = await repo.create_request(
                title=title,
                description=description,
                source=source,
                created_by=str(user_id) if user_id else None,
                org_id=str(org_id),
                dependency_policy=dependency_policy,
                memory_ids=memory_ids,
                target_repo=target_repo or None,
                target_paths=target_paths,
                force_pending_approval=(memory_scope == "user"),
                goal_id=goal_id or None,
                goal_milestone_index=goal_milestone_index,
                backend_id=backend_id,
                requested_model=requested_model,
                decomposition_mode=(
                    decomposition_mode or DECOMPOSITION_MODE_PLANNER
                ),
            )

        # Skip outcome — translate the DB-layer reason into actionable
        # guidance for the planner. Every branch must emit STOP-level
        # language so the model doesn't try to "work around" the refusal.
        if req.get("status") == "skipped":
            reason = req.get("reason", "")
            notes_by_reason = {
                "milestone_not_active": (
                    "STOP. The milestone you named is NOT currently active "
                    "on this goal. Either the milestone has already been "
                    "completed (in which case the work is already done) or "
                    "you picked the wrong index. Re-fetch the planning "
                    "targets via the planning-targets endpoint."
                ),
                "milestone_not_yet_active": (
                    "STOP. The milestone has a start_after date that is "
                    "still in the future. Skip this milestone — it is not "
                    "plannable yet."
                ),
                "milestone_required": (
                    "STOP. This goal has milestones; you must specify "
                    "goal_milestone_index. Pick the active one from "
                    "list_planning_targets."
                ),
                "milestone_out_of_range": (
                    "STOP. goal_milestone_index is out of range for this "
                    "goal's milestones array. Re-read planning-targets."
                ),
                "milestone_not_found": (
                    "STOP. No milestone exists at that index. Re-read "
                    "planning-targets."
                ),
                "goal_completed": (
                    "STOP. This goal is already completed/abandoned. Do "
                    "NOT create work for it."
                ),
                "goal_not_found": (
                    "STOP. goal_id does not refer to an active goal "
                    "memory in this org."
                ),
                "duplicate_goal_milestone": (
                    "STOP. An open request already targets this exact goal "
                    "milestone. Do NOT create duplicate work — reuse the "
                    "existing request (existing_request_id) or pick a "
                    "different milestone."
                ),
            }
            return json.dumps({
                "status": "skipped",
                "reason": reason,
                "detail": req.get("detail", ""),
                "existing_request_id": req.get("existing_request_id"),
                "note": notes_by_reason.get(
                    reason,
                    "STOP. The system refused this request. Re-evaluate "
                    "before retrying.",
                ),
            })

        # If this MCP request was made by a persisted chat/LLM session, attach
        # the created request back to that session. The IDs come from trusted
        # HTTP headers injected by the chat server, not from model-authored
        # tool arguments, so lineage cannot be hallucinated by the model.
        llm_context = get_llm_context()
        if llm_context.get("session_id") and req.get("id"):
            try:
                from lucent.db.llm_sessions import LLMSessionRepository

                pool = await _get_pool()
                session_repo = LLMSessionRepository(pool)
                await session_repo.link_request(
                    llm_context["session_id"],
                    str(req["id"]),
                    org_id=str(org_id),
                    message_id=llm_context.get("message_id"),
                    relation="created",
                )
            except Exception:
                logger.debug("Failed to link request to LLM session", exc_info=True)

        result = {
            "id": str(req["id"]),
            "title": req["title"],
            "status": req["status"],
            "decomposition_mode": req.get("decomposition_mode")
            or DECOMPOSITION_MODE_PLANNER,
        }
        # What happens next. The daemon owns execution, but results are pushed
        # back INTO this conversation: a report card lands in the transcript and
        # (when the conversation is idle) a reply turn is generated. Say so,
        # because a caller that does not know this will either poll the
        # Requests UI or — worse — tell the person it has no way to know what
        # happened to work it started itself.
        if llm_context.get("session_id"):
            result["reporting"] = {
                "to": "this conversation",
                "how": (
                    "When the request or any of its tasks settles, a report card "
                    "is appended to this conversation's transcript and, if the "
                    "conversation is idle, a reply turn is generated."
                ),
                "answer_from": (
                    "The `--- DELEGATED WORK ---` block in your context already "
                    "describes this request and its live task state. Do not say you "
                    "have no way to know; do not poll for status."
                ),
                "next_turn_note": (
                    "Do not wait for it in this turn. Continue the conversation; the "
                    "result will arrive on its own."
                ),
            }
        # Planning outcome. Reporting it is not cosmetic: without these the
        # caller cannot tell whether its plan actually landed, and will be
        # tempted to "verify" by adding the tasks again — the exact duplication
        # this path exists to prevent.
        if prepared_specs:
            task_ids = req.get("task_ids") or []
            result["tasks_created"] = int(req.get("tasks_created") or len(task_ids))
            result["task_ids"] = task_ids
        # If the returned title doesn't match what we asked for, this was a dedup hit
        if req["title"] != title:
            result["deduplicated"] = True
            result["note"] = (
                "An active request already exists for this goal memory. "
                "Do NOT create new tasks — work is already in progress."
            )
        elif prepared_specs and result.get("tasks_created") == 0:
            # Dedup or refusal handed back an existing request instead of
            # writing this plan; say so explicitly so nobody assumes the tasks
            # are queued.
            result["note"] = (
                "An existing request was returned instead of creating this plan. "
                "Its current tasks are the ones that will run."
            )
        return json.dumps(result)

    @mcp.tool(
        annotations=CREATE_ONLY,
        description="""Create a task within a tracked request.

Use after create_request to break a request into individual tasks that agents will execute.
Each task can be assigned to a specific agent type and will be dispatched in sequence_order.

IMPORTANT: The agent_type must match an approved agent definition in /definitions.
Tasks with unrecognized or inaccessible agent types will be rejected. Use
list_agent_definitions(status='active') or check /definitions to see which
agents are available to the request owner.

TASK KINDS: Call list_task_kinds() before creating non-standard work.
``agent_type`` is *who* does the work; ``task_kind`` + ``execution_config`` is
*how* it executes. The default kind is ``agent``; ``decision`` and ``fusion``
currently accept their legacy config fields. The ``script`` kind runs a program
inside an approved sandbox template and requires ``sandbox_template_id``. For a
new kind use its catalog
entry's config schema and pass ``task_kind`` + ``execution_config`` rather than
inventing a new agent type.

SANDBOX POLICY: Tasks that need a sandbox MUST reference an approved sandbox
template via ``sandbox_template_id``. Inline ``sandbox_config`` is no longer
accepted from planners — first call ``list_sandbox_templates`` to see what's
approved, and if nothing fits, call ``propose_sandbox_template`` to submit a
new design for review.

REMOTE POLICY: To run the task on another machine (a laptop, build box, or any
host running the Lucent remote agent) instead of locally, call ``list_remotes``
first and pass the chosen remote's id as ``remote_target_id``. A remote
executes the task in its own environment, so ``remote_target_id`` cannot be
combined with ``sandbox_template_id`` / ``sandbox_overrides``. The task stays
queued until that remote polls and claims it — it is invisible to local
dispatch.

The description you write must match that remote's executor — check the
``description_contract`` field returned by ``list_remotes``. A remote running
the ``shell`` executor only executes commands inside a fenced code block
tagged ``sh``, ``bash``, ``shell``, ``zsh``, or ``console``; prose alone
executes nothing and the task fails. Example of a description a ``shell``
remote can run::

    Report this host's identity.

    ```sh
    uname -a
    df -h /
    ```

Args:
    request_id: ID of the parent request.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    title: Short descriptive title for the task
    description: Full task instructions for the agent
    agent_type: Name of an approved agent definition to handle this task
    model: LLM model to use for this task. Optional — if not set, the daemon
        picks a default (or inherits the request's ``requested_model``). See
        list_available_models for options. WARNING: a model name alone cannot
        select a coding engine; Ollama models are stored on engine=langchain,
        so they always resolve to LangChain unless ``backend_id`` is set.
    reasoning_effort: Optional reasoning/thinking level for models that expose
        selectable levels. Must be one of the chosen model's allowed values.
    sequence_order: Execution order (0-based, lower runs first)
    parent_task_id: Optional \u2014 ID of parent task for sub-tasks.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    sandbox_template_id: UUID of an approved sandbox template (required for
        tasks that need a sandbox; use list_sandbox_templates to discover IDs).
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    sandbox_overrides: Optional dict of fields to override on top of the
        template (currently supports: ``repo_url``, ``branch``,
        ``timeout_seconds``, ``output_mode``, ``commit_approved``,
        ``reuse_within_request``). All other
        sandbox parameters come from the template and cannot be overridden.
        Set ``reuse_within_request`` to true only for sequential tasks in the
        same request that intentionally need the same workspace. Give those
        tasks increasing ``sequence_order`` values.
    output_contract: Optional structured output contract dict:
        {json_schema: {...}, on_failure: fail|fallback|retry_then_fallback, max_retries: int}
    task_kind: Optional executor kind from list_task_kinds(). Defaults to
        inference from the legacy fields: decision_config (or
        agent_type='decision-step') → 'decision'; fusion_config → 'fusion';
        otherwise 'agent'. New kinds should use task_kind + execution_config.
    execution_config: Generic per-kind config payload. For decision/fusion it is
        equivalent to decision_config/fusion_config; using both forms together
        is rejected. See list_task_kinds() for each kind's schema and examples.
    decision_config: Optional decision-step payload — requires agent_type
        'decision-step': {questions: [{name, type: noul|choice|score, instructions,
        criteria?}], state?: {...}, model?: <decision model id>,
        threshold_policy?: {questions: {name: {min}}, on_fail:
        fail_task|needs_review|stop_flow}}.
        Dispatched to a System One decision model without an agent session.
        Choose the model from list_available_models(category='decision')
        ``decision_models``; if omitted here and in ``model``, the daemon
        selects an available decision model. ``backend_id``, ``output_contract``,
        ``fusion_config``, and model "auto" do not apply. Prefer
        task_kind='decision' + execution_config for new callers.
    fusion_config: Optional fusion payload — requires a chat agent_type (never
        decision-step): {mode: best_of_n|synthesize, candidates: {models: [ids]} |
        {count: n}, arbiter: {model?, questions: [<decision questions>],
        threshold_policy?}, synthesis?: {model}, refine?: {model,
        max_refine_passes}}. Runs several candidate chat models for this task,
        scores every candidate with one decision-model call, and settles on the
        best candidate (best_of_n) or synthesizes a merged answer (synthesize),
        with an optional bounded refine pass. Gated by the fusion.* runtime
        settings (off by default); model access applies to every named model.
    backend_id: Optional coding-engine backend to run this task on (e.g. a
        Codex or Claude Code backend, optionally against a local model server).
        Call list_engines to see the available backends and their IDs. Omit to
        inherit the request's ``backend_id`` (if any) or use the default
        routing. For a local-provider backend, set ``model`` to one of that
        backend's models unless it declares a default.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    remote_target_id: Optional id of a registered remote instance (from
        list_remotes) that should execute this task. A remote runs the work in
        its own environment; the task is invisible to local dispatch until that
        remote claims it. Cannot be combined with ``sandbox_template_id`` or
        ``sandbox_overrides``. Agent tasks only — decision/fusion tasks execute
        in-process.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    execution_config: For an ``agent`` task, only ``{"executor": "engine"}``
        (plus an optional ``timeout_seconds``) is accepted, and it is meaningful
        only together with ``remote_target_id``. It makes the remote run a real
        model-driven agent session rather than executing a fenced shell block,
        and requires ``backend_id`` and ``model``. Decision/fusion tasks pass
        their own config here instead.

Returns: JSON with the created task including its ID, or an error
if the agent type is not approved or the sandbox template is invalid."""
    )
    async def create_task(
        request_id: str,
        title: str,
        description: str = "",
        agent_type: str = "code",
        model: str | None = None,
        reasoning_effort: str | None = None,
        sequence_order: int = 0,
        parent_task_id: str | None = None,
        sandbox_template_id: str | None = None,
        sandbox_overrides: dict | None = None,
        output_contract: dict | None = None,
        task_kind: str | None = None,
        execution_config: dict | None = None,
        decision_config: dict | None = None,
        fusion_config: dict | None = None,
        backend_id: str | None = None,
        remote_target_id: str | None = None,
    ) -> str:
        user_id, org_id, user_role, _, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        if not user_id:
            return json.dumps({"error": "No user context"})

        from lucent.task_kinds import (
            UnknownTaskKindError,
            resolve_task_kind,
            validate_task_kind_payload,
        )

        try:
            resolved_kind = resolve_task_kind(
                kind=task_kind,
                agent_type=agent_type,
                decision_config=decision_config,
                fusion_config=fusion_config,
            )
        except UnknownTaskKindError as exc:
            return json.dumps({"error": str(exc)})
        if execution_config is not None and (
            decision_config is not None or fusion_config is not None
        ):
            return json.dumps(
                {
                    "error": (
                        "Provide execution_config or the legacy "
                        "decision_config/fusion_config, not both"
                    )
                }
            )
        if resolved_kind == "agent" and (
            decision_config is not None or fusion_config is not None
        ):
            return json.dumps(
                {
                    "error": (
                        "decision_config/fusion_config require their matching "
                        "task kind"
                    )
                }
            )
        effective_config = execution_config
        if effective_config is None:
            if resolved_kind == "decision":
                effective_config = decision_config
            elif resolved_kind == "fusion":
                effective_config = fusion_config
        try:
            validate_task_kind_payload(resolved_kind, effective_config)
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        # Mirror the generic config onto the legacy fields so existing
        # validation and dispatch paths keep working.
        if execution_config is not None:
            if resolved_kind == "decision" and decision_config is None:
                decision_config = execution_config
            elif resolved_kind == "fusion" and fusion_config is None:
                fusion_config = execution_config

        from lucent.settings import custom_tooling_enabled, sandboxes_enabled

        org_sandboxes_enabled = sandboxes_enabled(organization_id=org_id)
        if (sandbox_template_id or sandbox_overrides) and not org_sandboxes_enabled:
            return json.dumps(
                {
                    "error": (
                        "Sandboxes are disabled for this organization by the "
                        "features.sandboxes_enabled setting"
                    ),
                    "code": 409,
                    "sandboxes_enabled": False,
                    "custom_tooling_enabled": False,
                }
            )
        if sandbox_template_id or sandbox_overrides:
            # Authoring-time entitlement gate beside the setting check above.
            from lucent.services.entitlements import (
                CAPABILITY_SANDBOXES,
                capability_gate_message,
            )

            gate_error = await capability_gate_message(org_id, CAPABILITY_SANDBOXES)
            if gate_error:
                return json.dumps(
                    {"error": gate_error, "code": 409, "capability": CAPABILITY_SANDBOXES}
                )

        # --- Remote targeting (Agent Control Protocol) --------------------
        # Validated here, not just in the repository, so the model gets an
        # actionable message listing the remotes it can actually use.
        remote_name: str | None = None
        if remote_target_id:
            if sandbox_template_id or sandbox_overrides:
                return json.dumps(
                    {
                        "error": (
                            "remote_target_id cannot be combined with "
                            "sandbox_template_id or sandbox_overrides — a "
                            "remote executes the task in its own environment"
                        )
                    }
                )
            if resolved_kind != "agent":
                return json.dumps(
                    {
                        "error": (
                            f"remote_target_id applies to agent tasks only; "
                            f"this task is {resolved_kind!r} and runs "
                            "in-process"
                        )
                    }
                )
            remote, remote_error = await _resolve_remote_target(
                {"pool": await _get_pool(), "org_id": str(org_id)},
                str(remote_target_id),
            )
            if remote_error:
                return json.dumps({"error": remote_error})
            remote_name = remote["name"]

        # --- Remote engine sessions ---------------------------------------
        # Asking a remote to run a model-driven session is only meaningful for
        # a pinned agent task, and only if that remote reported it can execute
        # one. Checking here means the model gets a specific reason instead of
        # a task that fails after dispatch.
        requested_executor = ""
        if isinstance(effective_config, dict):
            requested_executor = str(
                effective_config.get("executor") or ""
            ).strip().lower()
        if requested_executor in {"engine", "agent"}:
            if not remote_target_id:
                return json.dumps(
                    {
                        "error": (
                            "execution_config.executor='engine' only applies to "
                            "a task pinned to a remote via remote_target_id."
                        )
                    }
                )
            caps = _remote_capabilities(
                (remote or {}).get("capabilities")
            )
            advertised = caps.get("executors")
            can_engine = str(caps.get("executor") or "").lower() == "engine" or (
                isinstance(advertised, list) and "engine" in advertised
            )
            if not can_engine:
                return json.dumps(
                    {
                        "error": (
                            f"Remote '{remote_name}' has not reported that it can "
                            "run an agent session. Its executor is "
                            f"{caps.get('executor')!r} and its advertised "
                            f"executors are {advertised!r}. Update the remote "
                            "agent to an executor list including 'engine', or "
                            "write the work as a fenced shell block instead."
                        )
                    }
                )
            if not (backend_id or model):
                return json.dumps(
                    {
                        "error": (
                            "A remote engine session needs an explicit backend_id "
                            "(see list_engines) and usually a model, so the "
                            "remote knows which engine to run."
                        )
                    }
                )

        if sequence_order < 0:
            return json.dumps({"error": "sequence_order must be >= 0"})

        # Decision-step pairing and payload validation. availability checks
        # mirror the REST surface: a decision task needs an accessible
        # decision-class model, and normal tool-capable model validation
        # does not apply to it.
        if resolved_kind == "decision":
            from lucent.db.models import (
                ModelRepository,
                decision_models_available_for_user,
                get_authorized_models_pool,
            )
            from lucent.db.requests import validate_decision_config
            from lucent.llm.model_auto import is_auto_model
            from lucent.model_registry import validate_decision_model

            try:
                validate_decision_config(decision_config)
            except ValueError as exc:
                return json.dumps({"error": str(exc)})
            if not decision_config:
                return json.dumps(
                    {"error": "agent_type 'decision-step' requires decision_config"}
                )
            if agent_type != "decision-step":
                return json.dumps(
                    {"error": "decision_config requires agent_type 'decision-step'"}
                )
            if output_contract:
                return json.dumps(
                    {
                        "error": (
                            "A decision-step task carries its own question "
                            "schema — output_contract cannot be combined with "
                            "decision_config"
                        )
                    }
                )
            if backend_id:
                return json.dumps(
                    {
                        "error": (
                            "decision-step tasks run on the decision API and do "
                            "not use backend_id"
                        )
                    }
                )
            if decision_config.get("model") and model:
                return json.dumps(
                    {
                        "error": (
                            "Set the decision model either via "
                            "decision_config.model or the task's model field, "
                            "not both"
                        )
                    }
                )
            decision_model = model or decision_config.get("model") or ""
            if is_auto_model(decision_model):
                return json.dumps(
                    {
                        "error": (
                            'Model "auto" applies to chat tasks — decision-step '
                            "tasks name a decision model directly"
                        )
                    }
                )
            model_pool_probe = await get_authorized_models_pool(
                await _get_pool(), {"id": str(user_id), "organization_id": str(org_id)}
            )
            if decision_model:
                error = validate_decision_model(decision_model)
                if error:
                    return json.dumps({"error": error})
                if not await ModelRepository(model_pool_probe).get_usable_model(
                    decision_model
                ):
                    return json.dumps({"error": "Model is not available to this user"})
            else:
                available = await decision_models_available_for_user(
                    await _get_pool(), user_id=str(user_id), org_id=str(org_id)
                )
                if not available:
                    return json.dumps(
                        {
                            "error": (
                                "No enabled decision-class model is available "
                                "to this user. Add and grant a decision model "
                                "before creating decision steps."
                            )
                        }
                    )

        # Fusion pairing, flag gating, and payload validation. Mirrors the
        # REST surface: candidate / synthesis / refine models are
        # chat-class and the arbiter is decision-class; the fusion.* mode
        # flags gate each mode at authoring time.
        if resolved_kind == "fusion":
            from lucent.db.requests import validate_fusion_config
            from lucent.model_registry import (
                validate_decision_model,
                validate_model,
            )
            from lucent.settings import (
                fusion_best_of_n_enabled,
                fusion_max_candidates,
                fusion_synthesis_enabled,
            )

            if decision_config:
                return json.dumps(
                    {
                        "error": (
                            "Provide either fusion_config or decision_config, "
                            "not both"
                        )
                    }
                )
            try:
                validate_fusion_config(
                    fusion_config,
                    max_candidates=fusion_max_candidates(organization_id=org_id),
                    best_of_n_enabled=fusion_best_of_n_enabled(organization_id=org_id),
                    synthesis_enabled=fusion_synthesis_enabled(organization_id=org_id),
                )
            except ValueError as exc:
                return json.dumps({"error": str(exc)})
            if agent_type == "decision-step":
                return json.dumps(
                    {
                        "error": (
                            "fusion_config requires a chat agent — decision-step "
                            "tasks are executed by the decision model directly"
                        )
                    }
                )

            fusion_chat_model_specs: list[tuple[str, str]] = []
            candidates = fusion_config.get("candidates") or {}
            for candidate_model in candidates.get("models") or []:
                fusion_chat_model_specs.append(
                    (f"fusion candidate '{candidate_model}'", candidate_model)
                )
            synthesis_section = fusion_config.get("synthesis") or {}
            synthesis_model = (
                synthesis_section.get("model")
                if isinstance(synthesis_section, dict)
                else None
            )
            if synthesis_model:
                fusion_chat_model_specs.append(("fusion synthesis", synthesis_model))
            refine_section = fusion_config.get("refine")
            refine_model = (
                refine_section.get("model") if isinstance(refine_section, dict) else None
            )
            if refine_model:
                fusion_chat_model_specs.append(("fusion refine", refine_model))

            from lucent.db.models import (
                ModelRepository,
                get_authorized_models_pool,
            )

            fusion_model_pool = await get_authorized_models_pool(
                await _get_pool(), {"id": str(user_id), "organization_id": str(org_id)}
            )
            for label, fusion_chat_model in fusion_chat_model_specs:
                error = validate_model(fusion_chat_model, require_tools=True)
                if error:
                    return json.dumps({"error": f"{label}: {error}"})
                if not await ModelRepository(fusion_model_pool).get_usable_model(
                    fusion_chat_model
                ):
                    return json.dumps(
                        {"error": f"{label} model is not available to this user"}
                    )
            arbiter_section = fusion_config.get("arbiter")
            arbiter_model = (
                arbiter_section.get("model")
                if isinstance(arbiter_section, dict)
                else None
            ) or None
            if arbiter_model:
                arbiter_error = validate_decision_model(arbiter_model)
                if arbiter_error:
                    return json.dumps({"error": f"fusion arbiter: {arbiter_error}"})
                if not await ModelRepository(fusion_model_pool).get_usable_model(
                    arbiter_model
                ):
                    return json.dumps(
                        {"error": "fusion arbiter model is not available to this user"}
                    )

        # Validate model against registry (chat tasks only — decision tasks
        # validated above with the decision-class rules)
        if model and not decision_config:
            from lucent.llm.model_auto import split_auto_sentinel
            from lucent.settings import auto_selection_enabled

            is_auto, auto_error = split_auto_sentinel(
                model,
                enabled=auto_selection_enabled(organization_id=str(org_id)),
            )
            if auto_error:
                return json.dumps({"error": auto_error})
            if is_auto and agent_type == "decision-step":
                return json.dumps(
                    {
                        "error": (
                            'Model "auto" applies to chat tasks — decision-step '
                            "tasks name a decision model directly"
                        )
                    }
                )
            if not is_auto:
                from lucent.model_registry import (
                    validate_model,
                    validate_reasoning_effort,
                )

                error = validate_model(model, require_tools=True)
                if error:
                    return json.dumps({"error": error})
                from lucent.db.models import (
                    ModelRepository,
                    get_authorized_models_pool,
                )

                # Usage is clearance-driven and default-deny — same gate the
                # picker applies.
                model_pool = await get_authorized_models_pool(
                    await _get_pool(),
                    {"id": str(user_id), "organization_id": str(org_id)},
                )
                if not await ModelRepository(model_pool).get_usable_model(model):
                    return json.dumps({"error": "Model is not available to this user"})
                effort_error = validate_reasoning_effort(model, reasoning_effort)
                if effort_error:
                    return json.dumps({"error": effort_error})
        elif reasoning_effort:
            return json.dumps({"error": "reasoning_effort requires model"})

        # Validate agent_type resolves to an approved definition
        from lucent.db import get_pool
        from lucent.db.definitions import DefinitionRepository, get_authorized_definitions_pool

        # Usage is clearance-driven and default-deny: only agents this
        # principal is granted may be dispatched.
        pool = await get_pool()
        agent_pool = await get_authorized_definitions_pool(
            pool, {"id": str(user_id), "organization_id": str(org_id)}
        )
        def_repo = DefinitionRepository(agent_pool)
        agents = (
            await def_repo.list_agents_accessible_by(
                str(user_id),
                str(org_id),
                status="active",
                limit=200,
            )
        )["items"]
        active_names = {a["name"] for a in agents}
        if resolved_kind != "script" and agent_type and agent_type not in active_names:
            avail = sorted(active_names) if active_names else "none — approve definitions first"
            return json.dumps(
                {
                    "error": f"No approved agent definition for '{agent_type}'. "
                    f"Create and approve one at /definitions before assigning tasks. "
                    f"Available agents: {avail}",
                }
            )

        # Sandbox policy: template-only. Resolve and validate the template
        # here, materializing the inline sandbox_config the daemon expects so
        # we keep a single dispatch path. Overrides are limited to a small,
        # safe whitelist.
        sandbox_config: dict | None = None
        resolved_template: dict | None = None
        if sandbox_template_id:
            from lucent.db.sandbox_template import (
                SandboxTemplateRepository,
                get_authorized_templates_pool,
            )

            # Usage is clearance-driven and default-deny — the caller must
            # have a clearance on the template (own / group / built-in org
            # grant), not merely share its organization.
            tpl_pool = await get_authorized_templates_pool(
                pool, {"id": str(user_id), "organization_id": str(org_id)}
            )
            tpl_repo = SandboxTemplateRepository(tpl_pool)
            try:
                tpl = await tpl_repo.get_usable_template(sandbox_template_id)
            except Exception as exc:
                return json.dumps(
                    {"error": f"Invalid sandbox_template_id: {exc}"}
                )
            if not tpl:
                accessible = await tpl_repo.list_templates_accessible_by(
                    str(user_id), str(org_id), status="approved"
                )
                return json.dumps(
                    {
                        "error": (
                            f"Sandbox template {sandbox_template_id} not found "
                            f"or not cleared for this user."
                        ),
                        "available_templates": [
                            {"id": str(t["id"]), "name": t["name"]}
                            for t in accessible["items"]
                        ],
                        "hint": (
                            "Call list_sandbox_templates to discover IDs, or "
                            "propose_sandbox_template to submit a new design."
                        ),
                    }
                )
            if tpl.get("status") != "approved":
                return json.dumps(
                    {
                        "error": (
                            f"Sandbox template '{tpl.get('name')}' has status "
                            f"{tpl.get('status')!r} — only 'approved' templates "
                            "may be referenced by tasks. A human admin must "
                            "approve it first."
                        )
                    }
                )
            sandbox_config = tpl_repo.to_sandbox_config(tpl)
            resolved_template = tpl

            allowed_overrides = {
                "repo_url",
                "branch",
                "timeout_seconds",
                "output_mode",
                "commit_approved",
                "reuse_within_request",
            }
            if sandbox_overrides:
                bad = set(sandbox_overrides) - allowed_overrides
                if bad:
                    return json.dumps(
                        {
                            "error": (
                                f"sandbox_overrides may only set "
                                f"{sorted(allowed_overrides)}; rejected keys: "
                                f"{sorted(bad)}. Anything else must be baked "
                                "into a new sandbox template via "
                                "propose_sandbox_template."
                            )
                        }
                    )
                for k, v in sandbox_overrides.items():
                    sandbox_config[k] = v
                sandbox_config["_template_overrides"] = dict(sandbox_overrides)
        elif sandbox_overrides:
            return json.dumps(
                {
                    "error": (
                        "sandbox_overrides requires sandbox_template_id. "
                        "Pick an approved template first."
                    )
                }
            )

        # Script tasks: a program, not an agent. The template is mandatory and
        # a git source is checked against the template's network allowlist.
        if resolved_kind == "script":
            from lucent.script_tasks import validate_script_task

            try:
                validate_script_task(
                    config=effective_config,
                    sandbox_template_id=sandbox_template_id,
                    sandbox_config=sandbox_config,
                    template_config=resolved_template,
                )
            except ValueError as exc:
                return json.dumps({"error": str(exc)})

        repo = await _get_request_repository()
        parent_request = await repo.get_request(request_id, str(org_id))
        if not parent_request:
            return json.dumps({"error": "Request not found"})

        # Ownership gate: a caller may only attach tasks to a request they
        # own (request.created_by == caller). This aligns with the per-user
        # cognitive cycle, where each scoped session can only see and act
        # on its own user's requests. Org admins/owners are exempt so they
        # can fix or augment work across the org from the UI/MCP.
        request_owner_id = parent_request.get("created_by")
        if user_role not in ("admin", "owner"):
            if not request_owner_id or str(request_owner_id) != str(user_id):
                return json.dumps(
                    {
                        "error": (
                            "You may only create tasks on a request you own. "
                            "This request belongs to another user. If you "
                            "need to add work to it, ask the owner or an "
                            "organization admin."
                        )
                    }
                )

        requesting_user_id = request_owner_id
        if backend_id:
            from lucent.llm.backend_selection import validate_backend_selection

            backend_error = await validate_backend_selection(
                await _get_pool(), backend_id, org_id=str(org_id), model_id=model
            )
            if backend_error:
                return json.dumps({"error": backend_error})
        try:
            task = await repo.create_task(
                request_id=request_id,
                title=title,
                org_id=str(org_id),
                description=description,
                agent_type=agent_type,
                sequence_order=sequence_order,
                parent_task_id=parent_task_id,
                model=model,
                reasoning_effort=reasoning_effort,
                sandbox_template_id=sandbox_template_id,
                sandbox_config=sandbox_config,
                requesting_user_id=str(requesting_user_id) if requesting_user_id else None,
                output_contract=output_contract,
                # When the generic field was used, let the repository mirror it
                # into the legacy columns; passing both would be ambiguous.
                decision_config=(
                    None if execution_config is not None else decision_config
                ),
                fusion_config=(
                    None if execution_config is not None else fusion_config
                ),
                backend_id=backend_id,
                task_kind=resolved_kind,
                execution_config=execution_config,
                remote_target_id=str(remote_target_id) if remote_target_id else None,
                authored_by_llm_session_id=get_llm_context().get("session_id"),
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps(
            {
                "id": str(task["id"]),
                "title": task["title"],
                "status": task["status"],
                "agent_type": task["agent_type"],
                "task_kind": task.get("task_kind"),
                "model": task.get("model"),
                "reasoning_effort": task.get("reasoning_effort"),
                "sandbox_template_id": (
                    str(task["sandbox_template_id"])
                    if task.get("sandbox_template_id")
                    else None
                ),
                "backend_id": (
                    str(task.get("backend_id")) if task.get("backend_id") else None
                ),
                "remote_target_id": (
                    str(task.get("remote_target_id"))
                    if task.get("remote_target_id")
                    else None
                ),
                "remote_name": remote_name,
                "sandboxes_enabled": org_sandboxes_enabled,
                "custom_tooling_enabled": custom_tooling_enabled(organization_id=org_id),
            }
        )

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List registered remote executors available for task targeting.

A remote is a non-local machine (another Lucent deployment, a laptop, a build
box, or any host running the Lucent remote agent client) that polls this
instance and runs the tasks pinned to it. Use this BEFORE creating a task that
should run somewhere other than the local environment, then pass the chosen
remote's ``id`` as ``remote_target_id`` on ``create_task`` or in a
``task_plan`` entry.

Returns JSON with ``remotes`` (id, name, description, status, last_seen_at,
capabilities, token expiry) plus ``remote_targeting`` guidance. Only ``active``
remotes can be targeted; ``disabled`` ones keep their pinned tasks queued but
cannot claim, and ``revoked`` remotes are omitted.

Targeting a remote is mutually exclusive with sandbox execution: a remote runs
the work in its own environment, so a task cannot be both remote-pinned and
sandboxed."""
    )
    async def list_remotes(include_disabled: bool = True) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        from lucent.db.remotes import RemoteRepository

        repo = RemoteRepository(await _get_pool())
        try:
            rows = await repo.list(str(org_id))
        except Exception as exc:  # noqa: BLE001 — surfaced to the model verbatim
            return json.dumps({"error": f"Could not read remote instances: {exc}"})

        remotes: list[dict] = []
        for row in rows:
            status = row.get("status")
            if status == "disabled" and not include_disabled:
                continue
            key_info = None
            try:
                key_info = await repo.get_key_expiry_info(
                    str(row["id"]), str(org_id)
                )
            except Exception:  # noqa: BLE001 — token info is advisory only
                logger.debug("Remote token info unavailable", exc_info=True)
            remotes.append(
                {
                    "id": str(row["id"]),
                    "name": row["name"],
                    "description": row.get("description") or "",
                    "status": status,
                    "targetable": status == "active",
                    "capabilities": _remote_capabilities(row.get("capabilities")),
                    "executor": _remote_executor(row.get("capabilities")),
                    "description_contract": _remote_description_contract(
                        row.get("capabilities")
                    ),
                    "last_seen_at": _iso_or_none(row.get("last_seen_at")),
                    "never_seen": not row.get("last_seen_at"),
                    "token_expires_at": (
                        _iso_or_none((key_info or {}).get("expires_at"))
                    ),
                }
            )

        active = [r for r in remotes if r["targetable"]]
        if active:
            hint = (
                "Pass one of these ids as remote_target_id on create_task, or "
                "in a task_plan entry. The task stays queued until that remote "
                "polls and claims it, and it is invisible to local dispatch. A "
                "remote-pinned task cannot also use sandbox_template_id. "
                "IMPORTANT: read each remote's description_contract before "
                "writing the task description — the contract decides what the "
                "remote can execute. A remote whose executor is 'shell' only "
                "runs fenced sh/bash/shell/zsh/console code blocks, so put the "
                "actual commands in one. A remote whose capabilities include "
                "'engine' can instead run a real agent session: set "
                "execution_config={'executor': 'engine'} together with "
                "backend_id and model, and write the description as ordinary "
                "prose."
            )
        elif remotes:
            hint = (
                "No remote is currently active. An owner must enable one at "
                "/sandboxes?tab=remotes before tasks can target it. Without an "
                "active remote, create the task without remote_target_id so "
                "local execution handles it."
            )
        else:
            hint = (
                "No remotes are registered in this organization. Create tasks "
                "without remote_target_id. To add one, an owner registers it at "
                "/sandboxes?tab=remotes and runs scripts/lucent_remote_agent.py "
                "on that machine."
            )

        return json.dumps(
            {
                "remotes": remotes,
                "active_count": len(active),
                "remote_targeting": hint,
            }
        )

    @mcp.tool(
        description="""List approved sandbox templates the planner can reference.

Use this BEFORE calling create_task whenever a task needs to run in a sandbox.
Returns the templates currently cleared for this user's use — built-in
templates, plus any organization-approved custom templates the user has a
clearance on.

If none of the returned templates fit the work you're planning, call
propose_sandbox_template to submit a new design for human review — do NOT
fall back to inline sandbox_config (it's no longer accepted)."""
    )
    async def list_sandbox_templates() -> str:
        user_id, org_id, user_role, _, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.settings import custom_tooling_enabled, sandboxes_enabled

        if not sandboxes_enabled(organization_id=org_id):
            return json.dumps(
                {
                    "approved": [],
                    "proposed_pending_review": [],
                    "sandboxes_enabled": False,
                    "custom_tooling_enabled": False,
                    "hint": (
                        "Sandboxes are disabled for this organization by the "
                        "features.sandboxes_enabled setting. Create tasks without a "
                        "sandbox template."
                    ),
                }
            )
        from lucent.db import get_pool
        from lucent.db.sandbox_template import (
            SandboxTemplateRepository,
            get_authorized_templates_pool,
        )

        pool = await get_pool()
        # Usage is clearance-driven and default-deny: the planner sees only
        # the templates cleared for its principal (own / group / built-in
        # org grant), not everything approved in the organization.
        tpl_pool = await get_authorized_templates_pool(
            pool, {"id": str(user_id), "organization_id": str(org_id)}
        )
        repo = SandboxTemplateRepository(tpl_pool)
        accessible = await repo.list_templates_accessible_by(
            str(user_id), str(org_id), status="approved"
        )
        approved = accessible["items"]
        # Proposals in review are management data: admins/owners see every
        # pending proposal, other principals only their own (proposals are
        # owned by their proposer, so the clearance filter suffices).
        if user_role in ("admin", "owner"):
            legacy_repo = SandboxTemplateRepository(pool)
            proposed = await legacy_repo.list_proposed(str(org_id))
        else:
            proposed_result = await repo.list_templates_accessible_by(
                str(user_id), str(org_id), status="proposed"
            )
            proposed = proposed_result["items"]

        def _summary(tpl: dict) -> dict:
            return {
                "id": str(tpl["id"]),
                "name": tpl["name"],
                "scope": tpl.get("scope"),
                "description": tpl.get("description", ""),
                "image": tpl.get("image"),
                "network_mode": tpl.get("network_mode"),
                "allowed_hosts": tpl.get("allowed_hosts") or [],
                "memory_limit": tpl.get("memory_limit"),
                "cpu_limit": float(tpl.get("cpu_limit", 0)) if tpl.get("cpu_limit") else None,
                "timeout_seconds": tpl.get("timeout_seconds"),
            }

        return json.dumps(
            {
                "approved": [_summary(t) for t in approved],
                "proposed_pending_review": [_summary(t) for t in proposed],
                "sandboxes_enabled": True,
                "custom_tooling_enabled": custom_tooling_enabled(organization_id=org_id),
                "hint": (
                    "Reference one of the approved templates by id via "
                    "create_task(sandbox_template_id=...). If none fit the "
                    "work, call propose_sandbox_template instead of falling "
                    "back to inline configs."
                ),
            }
        )

    @mcp.tool(
        description="""Propose a new sandbox template for human approval.

Use when none of the templates returned by list_sandbox_templates fit the
work you need to do. The proposed template is saved with status='proposed'
and shows up in the admin's review queue. It cannot be referenced by a task
until a human approves it (status='approved').

Be specific in ``reason`` — explain what the planner needs that no existing
template provides, so the reviewer can decide whether to approve it as a
one-off or promote it to a built-in.

Args:
    name: Unique template name (snake-case-or-dash, e.g. ``rust-cargo-builder``)
    description: What this sandbox is for and when to use it
    image: Docker image (must be a public/known image; reviewers verify this)
    reason: Why no existing template suffices and what's special about this one
    network_mode: 'none' (default), 'bridge', or 'allowlist'
    allowed_hosts: List of hosts (required when network_mode='allowlist')
    setup_commands: Commands to run after clone, before the agent task starts
    env_vars: Static environment variables (NEVER put secrets here)
    memory_limit: e.g. '2g'  (default '2g')
    cpu_limit: e.g. 2.0      (default 2.0)
    disk_limit: e.g. '10g'   (default '10g')
    timeout_seconds: Max wall-clock time per task (default 1800)
    working_dir: Default '/workspace'

Returns: JSON with the proposed template id and status."""
    )
    async def propose_sandbox_template(
        name: str,
        description: str,
        image: str,
        reason: str,
        network_mode: str = "none",
        allowed_hosts: list[str] | None = None,
        setup_commands: list[str] | None = None,
        env_vars: dict[str, str] | None = None,
        memory_limit: str = "2g",
        cpu_limit: float = 2.0,
        disk_limit: str = "10g",
        timeout_seconds: int = 1800,
        working_dir: str = "/workspace",
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id or not org_id:
            return json.dumps({"error": "Authentication required"})
        from lucent.settings import sandboxes_enabled

        if not sandboxes_enabled(organization_id=org_id):
            return json.dumps(
                {
                    "error": (
                        "Sandboxes are disabled for this organization by the "
                        "features.sandboxes_enabled setting"
                    ),
                    "code": 409,
                }
            )

        # Entitlement gate beside the setting check: a template proposal is
        # the first half of the sandbox lifecycle, and the binding enforcement
        # (dispatch, direct creation) refuses only consumption. Refusing the
        # proposal names the capability at the moment the organization asks
        # for custom tooling it does not have.
        from lucent.services.entitlements import (
            CAPABILITY_SANDBOXES,
            capability_gate_message,
        )

        gate_error = await capability_gate_message(org_id, CAPABILITY_SANDBOXES)
        if gate_error:
            return json.dumps(
                {"error": gate_error, "code": 409, "capability": CAPABILITY_SANDBOXES}
            )

        if network_mode not in {"none", "bridge", "allowlist"}:
            return json.dumps({"error": "network_mode must be 'none', 'bridge', or 'allowlist'"})
        if network_mode == "allowlist" and not allowed_hosts:
            return json.dumps(
                {
                    "error": (
                        "allowed_hosts is required when network_mode='allowlist'."
                    )
                }
            )
        # Reject an allowlist proposal on a stock image that cannot enforce it,
        # so the proposer learns now instead of at first dispatch.
        from lucent.sandbox.models import check_allowlist_image

        allowlist_error = check_allowlist_image(
            image,
            network_mode,
            allowed_hosts or [],
            setup_commands=setup_commands or [],
        )
        if allowlist_error:
            return json.dumps({"error": allowlist_error})

        from lucent.db import get_pool
        from lucent.db.sandbox_template import SandboxTemplateRepository

        pool = await get_pool()
        repo = SandboxTemplateRepository(pool)

        existing = await repo.get_by_name(name, str(org_id))
        if existing:
            return json.dumps(
                {
                    "error": (
                        f"A template named '{name}' already exists "
                        f"(status={existing.get('status')}). Pick a different "
                        "name or wait for the existing proposal to be reviewed."
                    ),
                    "existing_id": str(existing["id"]),
                }
            )

        try:
            tpl = await repo.create(
                name=name,
                organization_id=str(org_id),
                description=description,
                image=image,
                network_mode=network_mode,
                allowed_hosts=allowed_hosts or [],
                setup_commands=setup_commands or [],
                env_vars=env_vars or {},
                memory_limit=memory_limit,
                cpu_limit=cpu_limit,
                disk_limit=disk_limit,
                timeout_seconds=timeout_seconds,
                working_dir=working_dir,
                created_by=str(user_id),
                owner_user_id=str(user_id),
                scope="instance",
                status="proposed",
                proposed_by=str(user_id),
                proposal_reason=reason,
            )
        except Exception as exc:
            return json.dumps({"error": f"Failed to create proposal: {exc}"})

        return json.dumps(
            {
                "id": str(tpl["id"]),
                "name": tpl["name"],
                "status": tpl["status"],
                "note": (
                    "Submitted for human review. The template cannot be "
                    "referenced by a task until an admin approves it. Either "
                    "wait for approval, or — if the work is urgent — pick the "
                    "closest existing approved template and adapt the task "
                    "description to match its constraints."
                ),
            }
        )

    @mcp.tool(
        description="""Log a progress event on a tracked task.

Use during task execution to record progress, state changes, or noteworthy actions.
Events appear in the task's timeline in the UI.

Args:
    event_type: Type of event \u2014 'progress', 'info', 'warning',
        'agent_dispatched', 'agent_completed', etc.
    task_id: Optional ID of the task; defaults to the task this session is
        executing when it was dispatched for one.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    detail: Human-readable description of what happened

Returns: JSON confirmation."""
    )
    async def log_task_event(
        event_type: str,
        task_id: str = "",
        detail: str = "",
    ) -> str:
        # Anti-spoofing V6: require authentication
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        # An explicit id always wins; otherwise the session's own dispatch
        # binding is used. Both go through the same ownership check, so this
        # can never write to a task the caller could not name.
        received_task_id = str(task_id)
        repo = await _get_request_repository()
        resolved_task_id, task = await _resolve_caller_task(
            repo,
            task_id,
            user_id=user_id,
            org_id=org_id,
            user_role=user_role,
            memory_scope=memory_scope,
        )
        if resolved_task_id is None:
            return json.dumps(
                {
                    "error": (
                        "task_id is required: no task_id was supplied and this "
                        "session is not bound to a task. Pass the id of the "
                        "task this session is executing — the id shown in "
                        "your dispatch context."
                    )
                }
            )
        if not task:
            kind = await repo.classify_identifier(resolved_task_id, str(org_id))
            return json.dumps(
                {"error": _task_id_rejection_message(received_task_id, kind)}
            )
        try:
            event = await repo.add_task_event(
                resolved_task_id, event_type, detail, org_id=str(org_id)
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps({"id": str(event["id"]), "event_type": event_type})

    @mcp.tool(
        description="""Execute a shell command inside the sandbox assigned to the current task.

Use this for task work that must run in an approved sandbox, including network
checks against hosts allowed by the sandbox template. If sandbox_id is omitted,
Lucent resolves the current task's latest sandbox_created event.

Args:
    command: Shell command to execute in the sandbox
    sandbox_id: Optional sandbox ID; defaults to the current task sandbox.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    cwd: Optional working directory inside the sandbox
    timeout: Command timeout in seconds

Returns: JSON with exit_code, stdout, stderr, duration_ms, timed_out, and sandbox_id."""
    )
    async def exec_sandbox_command(
        command: str,
        sandbox_id: str | None = None,
        cwd: str | None = None,
        timeout: int = 300,
    ) -> str:
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        context = get_llm_context()
        task_id = _valid_uuid(context.get("task_id"))
        resolved_sandbox_id = _valid_uuid(sandbox_id)

        try:
            bounded_timeout = max(1, min(int(timeout), 3600))
        except (TypeError, ValueError):
            bounded_timeout = 300

        pool = await _get_pool()
        from lucent.db.requests import RequestRepository

        request_repo = RequestRepository(pool)
        if task_id and not await request_repo.get_task_summary(task_id, str(org_id)):
            return json.dumps({"error": "Current task not found"})

        if not resolved_sandbox_id:
            if not task_id:
                return json.dumps({"error": "sandbox_id is required outside task context"})
            event_row = await request_repo.get_latest_task_event(
                task_id,
                ["sandbox_created", "sandbox_reused"],
            )
            metadata = (
                _coerce_event_metadata(event_row["metadata"]) if event_row else {}
            )
            resolved_sandbox_id = _valid_uuid(metadata.get("sandbox_id"))
            if not resolved_sandbox_id:
                return json.dumps({"error": "No sandbox_created event for current task"})

        from lucent.sandbox.manager import get_sandbox_manager

        manager = get_sandbox_manager()
        info = await manager.get(resolved_sandbox_id, str(org_id))
        if not info:
            return json.dumps({"error": "Sandbox not found"})
        info_org_id = (
            info.get("organization_id")
            if isinstance(info, dict)
            else getattr(info, "organization_id", None)
        )
        if info_org_id and str(info_org_id) != str(org_id):
            return json.dumps({"error": "Sandbox not found"})
        # Ownership, not just org membership: a scoped session may only reach a
        # sandbox it created. Reported as "not found" so the caller learns
        # nothing about other tasks' sandboxes.
        if not _can_access_sandbox(
            info if isinstance(info, dict) else None,
            user_id=user_id,
            role=user_role,
            memory_scope=memory_scope,
        ):
            return json.dumps({"error": "Sandbox not found"})

        result = await manager.exec(
            resolved_sandbox_id,
            command,
            cwd=cwd,
            timeout=bounded_timeout,
        )
        return json.dumps(
            {
                "sandbox_id": resolved_sandbox_id,
                "exit_code": result.exit_code,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "duration_ms": result.duration_ms,
                "timed_out": result.timed_out,
            }
        )

    @mcp.tool(
        description="""Fetch a live weather forecast from Open-Meteo.

Use this for weather recommendation workflows that need current forecast data
without requiring a task sandbox. The tool is intentionally scoped to
api.open-meteo.com and returns the upstream JSON response plus request params.

Args:
    latitude: Forecast latitude
    longitude: Forecast longitude
    timezone: Forecast timezone, defaults to America/Detroit
    forecast_days: Number of forecast days, 1-7

Returns: JSON with Open-Meteo forecast data or an error."""
    )
    async def fetch_open_meteo_forecast(
        latitude: float,
        longitude: float,
        timezone: str = "America/Detroit",
        forecast_days: int = 1,
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        try:
            lat = float(latitude)
            lon = float(longitude)
        except (TypeError, ValueError):
            return json.dumps({"error": "latitude and longitude must be numeric"})
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            return json.dumps({"error": "latitude or longitude out of range"})

        try:
            days = max(1, min(int(forecast_days), 7))
        except (TypeError, ValueError):
            days = 1

        params = {
            "latitude": lat,
            "longitude": lon,
            "timezone": (timezone or "America/Detroit").strip() or "America/Detroit",
            "forecast_days": days,
            "temperature_unit": "fahrenheit",
            "wind_speed_unit": "mph",
            "precipitation_unit": "inch",
            "current": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "precipitation",
                    "rain",
                    "weather_code",
                    "wind_speed_10m",
                    "wind_gusts_10m",
                ]
            ),
            "hourly": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "precipitation_probability",
                    "precipitation",
                    "weather_code",
                    "wind_speed_10m",
                    "wind_gusts_10m",
                    "uv_index",
                ]
            ),
            "daily": ",".join(
                [
                    "temperature_2m_max",
                    "temperature_2m_min",
                    "precipitation_probability_max",
                    "precipitation_sum",
                    "wind_speed_10m_max",
                    "wind_gusts_10m_max",
                    "uv_index_max",
                    "weather_code",
                ]
            ),
        }
        url = "https://api.open-meteo.com/v1/forecast"
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                response = await client.get(url, params=params)
                response.raise_for_status()
                data = response.json()
        except Exception as exc:
            logger.warning("Open-Meteo forecast fetch failed", exc_info=True)
            return json.dumps({"error": f"Open-Meteo forecast fetch failed: {exc}"})

        return json.dumps({"provider": "open-meteo", "url": url, "params": params, "data": data})

    @mcp.tool(
        description="""Record a user-facing output/deliverable produced by a task.

Use this whenever a task produces something the user can open, inspect, or act on:
GitHub issues/PRs, sent emails, generated docs, files, deployments, memories,
or generic links from custom tooling. These outputs are shown prominently on
the request detail page instead of being buried inside raw task text.

Known output_type values: link, github_issue, github_pr, email, document, file,
memory, deployment, artifact, handoff, other. If output_type='link' and the URL is a
GitHub issue/PR or mailto/document URL, Lucent will infer a more specific type.

Args:
    task_id: ID of the task that produced the output. Optional — when omitted,
        the task this session is bound to is used.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    title: Short human-readable label
    url: Openable URL, if available
    output_type: Output classification for icon/display
    provider: Optional provider/integration name (github, gmail, google_docs, etc.)
    description: Optional one-sentence explanation
    external_id: Provider-native ID if no URL exists or as additional identity
    mime_type: Optional MIME type for files/documents
    metadata: Optional integration-specific metadata
    is_primary: Mark this as a primary deliverable for the request

Returns: JSON with the created output artifact."""
    )
    async def record_task_output(
        title: str,
        task_id: str = "",
        url: str = "",
        output_type: str = "link",
        provider: str = "",
        description: str = "",
        external_id: str = "",
        mime_type: str = "",
        metadata: dict | None = None,
        is_primary: bool = False,
    ) -> str:
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        # An explicit id always wins; otherwise the session's own dispatch
        # binding is used. Both go through the same ownership check, so the
        # fallback cannot reach a task the caller could not name.
        repo = await _get_request_repository()
        resolved_task_id, task = await _resolve_caller_task(
            repo,
            task_id,
            user_id=user_id,
            org_id=org_id,
            user_role=user_role,
            memory_scope=memory_scope,
        )
        if resolved_task_id is None:
            return json.dumps(
                {
                    "error": (
                        "task_id is required: no task_id was supplied and "
                        "this session is not bound to a task. Pass the id "
                        "of the task that produced this output — the id "
                        "shown in your dispatch context."
                    )
                }
            )
        if not task:
            return json.dumps({"error": "Task not found"})
        task_id = resolved_task_id

        try:
            output = await repo.create_task_output(
                task_id=task_id,
                org_id=str(org_id),
                created_by=str(user_id),
                output={
                    "output_type": output_type,
                    "provider": provider or None,
                    "title": title,
                    "description": description or None,
                    "url": url or None,
                    "external_id": external_id or None,
                    "mime_type": mime_type or None,
                    "metadata": metadata or {},
                    "is_primary": is_primary,
                },
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})

        def serialize(obj):
            if hasattr(obj, "isoformat"):
                return obj.isoformat()
            if isinstance(obj, UUID):
                return str(obj)
            return str(obj)

        return json.dumps(output, default=serialize)

    @mcp.tool(
        annotations=CREATE_ONLY,
        description="""Store a durable text file for the current user.

Use this when producing a report, Markdown document, plan, dataset, code sample,
or other text artifact the user should be able to review in Lucent and recall
later. In task context, task_id defaults to the current task and the file is
automatically recorded as a request output. The returned id can be attached to
a handoff reference with reference_type='user_file'.

Args:
    filename: File name including extension, such as report.md
    content: UTF-8 text content to store
    display_name: Optional user-facing title
    mime_type: Optional MIME type; inferred from filename by default
    task_id: Optional producing task; defaults to the current task.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    request_id: Optional owning request when there is no task.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    metadata: Optional structured provenance
    is_primary: Mark the generated request output as primary

Returns: JSON metadata with id, URL, content URL, and task output ID when linked."""
    )
    async def store_user_file(
        filename: str,
        content: str,
        display_name: str = "",
        mime_type: str = "",
        task_id: str = "",
        request_id: str = "",
        metadata: dict | None = None,
        is_primary: bool = False,
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        llm_context = get_llm_context()
        current_task_id = _valid_uuid(llm_context.get("task_id"))
        resolved_task_id = _valid_uuid(task_id) or current_task_id
        resolved_request_id = _valid_uuid(request_id) or _valid_uuid(
            llm_context.get("request_id")
        )
        from lucent.api.models import normalize_mime_type
        from lucent.storage import UserFileService

        # The stored value is later emitted as the download's Content-Type, so
        # validate it here too rather than trusting the tool caller.
        try:
            normalized_mime_type = (
                normalize_mime_type(mime_type) if (mime_type or "").strip() else None
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})

        try:
            item = await UserFileService(await _get_pool()).create(
                org_id=str(org_id),
                user_id=str(user_id),
                created_by=str(user_id),
                filename=filename,
                content=content.encode("utf-8"),
                display_name=display_name or None,
                mime_type=normalized_mime_type,
                task_id=resolved_task_id,
                request_id=resolved_request_id,
                session_id=_valid_uuid(llm_context.get("session_id")),
                turn_id=_valid_uuid(llm_context.get("turn_id")),
                message_id=_valid_uuid(llm_context.get("message_id")),
                metadata=metadata,
                is_primary=is_primary,
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps(item, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Replace the content of a durable user file.

Creates an immutable revision and records the trusted current chat, request,
and task context so the user can trace why the file changed. Previous content
remains in revision history.

Args:
    file_id: File ID returned by store_user_file or list_user_files. An exact
        filename is also accepted when it identifies one owned active file;
        use the ID when filenames are duplicated.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    content: Complete replacement UTF-8 content
    change_summary: Short explanation of what changed

Returns: Updated file metadata and the new revision. Store and retain the
returned ID for later revisions; call list_user_files before editing when the
file reference is unknown."""
    )
    async def edit_user_file(
        file_id: str,
        content: str,
        change_summary: str = "",
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id or not org_id:
            return json.dumps({"error": "Authentication required"})
        llm_context = get_llm_context()
        from lucent.storage import UserFileService

        try:
            item = await UserFileService(await _get_pool()).update(
                file_id=file_id,
                org_id=str(org_id),
                user_id=str(user_id),
                edited_by=str(user_id),
                content=content.encode("utf-8"),
                change_summary=change_summary or None,
                session_id=_valid_uuid(llm_context.get("session_id")),
                turn_id=_valid_uuid(llm_context.get("turn_id")),
                message_id=_valid_uuid(llm_context.get("message_id")),
                request_id=_valid_uuid(llm_context.get("request_id")),
                task_id=_valid_uuid(llm_context.get("task_id")),
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps(item, default=str)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List durable files owned by the current user.

Use this to find a previously generated file by name, date, request, or task.
Only files owned by the effective user are returned."""
    )
    async def list_user_files(limit: int = 50, offset: int = 0) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id or not org_id:
            return json.dumps({"error": "Authentication required"})
        from lucent.storage import UserFileService

        result = await UserFileService(await _get_pool()).repository.list_owned(
            str(org_id),
            str(user_id),
            limit=max(1, min(int(limit), 100)),
            offset=max(0, int(offset)),
        )
        return json.dumps(result, default=str)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""Read a durable text file owned by the current user.

Args:
    file_id: File ID returned by store_user_file or list_user_files. An exact
        filename is also accepted when it identifies one owned active file;
        use the ID when filenames are duplicated.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.

Returns file metadata and UTF-8 content. Binary files remain available through
their authenticated content URL but are not injected into agent context. Store
and retain the returned ID for later revisions; call list_user_files before
reading when the file reference is unknown."""
    )
    async def read_user_file(file_id: str) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id or not org_id:
            return json.dumps({"error": "Authentication required"})
        from lucent.storage import UserFileService

        service = UserFileService(await _get_pool())
        try:
            result = await service.read_owned(file_id, str(org_id), str(user_id))
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if not result:
            return json.dumps({"error": "File not found"})
        item, content = result
        item["revisions"] = await service.repository.list_revisions_owned(
            str(item["id"]), str(org_id), str(user_id)
        )
        if not item["mime_type"].startswith("text/") and item["mime_type"] not in {
            "application/json",
            "application/xml",
        }:
            return json.dumps(
                {"error": "File is not a text document", "file": item}, default=str
            )
        return json.dumps(
            {"file": item, "content": content.decode("utf-8", errors="replace")},
            default=str,
        )

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List projects owned by the current user.

Use this to discover a valid project_id before assigning a durable file with
set_file_project. Only projects for the effective user in the current
organization are returned.

Args:
    limit: Maximum projects to return (default 100, clamped to 200)
    offset: Pagination offset (default 0)

Returns: JSON with items (each including id, name, session_count, and
file_count), total_count, limit, offset, and has_more."""
    )
    async def list_projects(limit: int = 100, offset: int = 0) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.projects import ProjectRepository

        result = await ProjectRepository(await _get_pool()).list_owned(
            org_id=str(org_id),
            user_id=str(user_id),
            limit=max(1, min(int(limit), 200)),
            offset=max(0, int(offset)),
        )
        return json.dumps(result, default=str)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""Get one project owned by the current user, with member counts.

Args:
    project_id: Project ID returned by list_projects.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.

Returns: JSON with the project (id, name, instructions, created_at,
updated_at, session_count, file_count). Returns an error when the project is
not found for the current user; ownership is never widened."""
    )
    async def get_project(project_id: str) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.projects import ProjectRepository

        try:
            row = await ProjectRepository(await _get_pool()).get_owned_with_counts(
                project_id,
                org_id=str(org_id),
                user_id=str(user_id),
            )
        except ValueError:
            return json.dumps({"error": "Project not found"})
        if not row:
            return json.dumps({"error": "Project not found"})
        return json.dumps(row, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Create a project owned by the current user.

Args:
    name: Project name (required, 1-256 characters after trimming).
    instructions: Optional standing instructions stored on the project and
        injected as context for chats in it.

Returns: JSON with the created project (id, name, instructions, timestamps).
Use the returned id with update_project, get_project, set_memory_project,
set_file_project, and list_project_memories."""
    )
    async def create_project(name: str, instructions: str | None = None) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        cleaned = (name or "").strip()
        if not cleaned:
            return json.dumps({"error": "Project name is required"})
        if len(cleaned) > 256:
            return json.dumps(
                {"error": "Project name must be 256 characters or fewer"}
            )
        from lucent.db.projects import ProjectRepository

        row = await ProjectRepository(await _get_pool()).create(
            org_id=str(org_id),
            user_id=str(user_id),
            name=cleaned,
            instructions=instructions,
        )
        return json.dumps(row, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Update a project's name and/or standing instructions.

Only the fields you pass are changed; omitted fields keep their current value.

Args:
    project_id: Project ID returned by list_projects.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    name: New project name (1-256 characters after trimming).
    instructions: New standing instructions. Pass an empty string to clear
        them.

Returns: JSON with the updated project. Returns an error when nothing was
provided or the project is not found for the current user."""
    )
    async def update_project(
        project_id: str,
        name: str | None = None,
        instructions: str | None = None,
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        if name is None and instructions is None:
            return json.dumps(
                {"error": "Nothing to update: provide name and/or instructions"}
            )
        cleaned = None
        if name is not None:
            cleaned = name.strip()
            if not cleaned:
                return json.dumps({"error": "Project name cannot be empty"})
            if len(cleaned) > 256:
                return json.dumps(
                    {"error": "Project name must be 256 characters or fewer"}
                )
        from lucent.db.projects import ProjectRepository

        repo = ProjectRepository(await _get_pool())
        try:
            row = None
            if cleaned is not None:
                row = await repo.rename(
                    project_id,
                    org_id=str(org_id),
                    user_id=str(user_id),
                    name=cleaned,
                )
                if not row:
                    return json.dumps({"error": "Project not found"})
            if instructions is not None:
                row = await repo.set_instructions(
                    project_id,
                    org_id=str(org_id),
                    user_id=str(user_id),
                    instructions=instructions.strip() or None,
                )
                if not row:
                    return json.dumps({"error": "Project not found"})
        except ValueError:
            return json.dumps({"error": "Project not found"})
        return json.dumps(row, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Assign a durable file to a project, or clear its assignment.

Args:
    file_id: File ID returned by store_user_file or list_user_files. An exact
        filename is also accepted when it identifies one owned active file;
        use the ID when filenames are duplicated.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    project_id: Project ID returned by list_projects. Pass an empty string to
        clear the file's project assignment.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.

Returns: Updated file metadata on success. Returns an error when the file or
project is not found for the current user; ownership is never widened."""
    )
    async def set_file_project(file_id: str, project_id: str = "") -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.projects import ProjectNotFoundError, ProjectRepository
        from lucent.storage import UserFileService

        pool = await _get_pool()
        try:
            item = await UserFileService(pool).get_owned(
                file_id, str(org_id), str(user_id)
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if not item:
            return json.dumps({"error": "File not found"})
        try:
            row = await ProjectRepository(pool).set_file_project(
                str(item["id"]),
                project_id or None,
                org_id=str(org_id),
                user_id=str(user_id),
            )
        except ProjectNotFoundError:
            return json.dumps({"error": "Project not found"})
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if not row:
            return json.dumps({"error": "File not found"})
        return json.dumps(row, default=str)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List the memories filed into one project.

The project must belong to the current user. Only the caller's own memories
are returned — an individual memory stays private to its owner.

Args:
    project_id: Project ID returned by list_projects.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    limit: Maximum memories to return (default 100, clamped to 200)
    offset: Pagination offset (default 0)

Returns: JSON with items (each including id, type, content, tags, importance,
metadata, and timestamps), total_count, limit, offset, and has_more."""
    )
    async def list_project_memories(
        project_id: str, limit: int = 100, offset: int = 0
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.projects import ProjectNotFoundError, ProjectRepository

        try:
            result = await ProjectRepository(
                await _get_pool()
            ).list_memories_in_project(
                project_id,
                org_id=str(org_id),
                user_id=str(user_id),
                limit=max(1, min(int(limit), 200)),
                offset=max(0, int(offset)),
            )
        except ProjectNotFoundError:
            return json.dumps({"error": "Project not found"})
        except ValueError:
            return json.dumps({"error": "Project not found"})
        return json.dumps(result, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Assign one of your memories to a project, or clear its assignment.

Args:
    memory_id: The UUID of the memory to file. It must be owned by the current
        user; memories you can only read through a shared clearance are not
        moved.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    project_id: Project ID returned by list_projects. Pass an empty string to
        clear the memory's project assignment (back to unfiled).
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.

Returns: JSON with memory_id, the resulting project_id (null when cleared),
and moved (1 on success). Returns an error when the memory or project is not
found for the current user; ownership is never widened."""
    )
    async def set_memory_project(memory_id: str, project_id: str = "") -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db import MemoryRepository
        from lucent.db.projects import ProjectRepository

        try:
            memory_uuid = UUID(memory_id)
        except ValueError:
            return json.dumps({"error": f"Invalid memory ID format: {memory_id}"})

        pool = await _get_pool()
        memory = await MemoryRepository(pool).get(
            memory_uuid,
            organization_id=str(org_id),
            user_id=str(user_id),
        )
        if not memory or str(memory.get("user_id")) != str(user_id):
            return json.dumps({"error": "Memory not found"})

        projects = ProjectRepository(pool)
        if project_id:
            try:
                project = await projects.get_owned(
                    project_id,
                    org_id=str(org_id),
                    user_id=str(user_id),
                )
            except ValueError:
                return json.dumps({"error": "Project not found"})
            if not project:
                return json.dumps({"error": "Project not found"})

        moved = await projects.set_memories_project_bulk(
            [str(memory_uuid)],
            project_id or None,
            org_id=str(org_id),
            user_id=str(user_id),
        )
        if not moved:
            return json.dumps({"error": "Memory not found"})
        return json.dumps(
            {
                "memory_id": str(memory_uuid),
                "project_id": project_id or None,
                "moved": moved,
            }
        )

    @mcp.tool(
        annotations=CREATE_ONLY,
        description="""Send a Handoff to the user.

Use this when a task/workflow says to "send a handoff", "provide a handoff",
"hand this to the user", share an update the user should read, or ask a
question before continuing. This creates a visible item in Handoffs at
`/handoffs/{id}`.

Important: do NOT merely write a section named "Handoff" in your final task
output. Call this tool so the user gets an actual Handoffs item. Use
`record_task_output` instead when you produced a durable artifact that belongs
on the Activity request page, such as a PR, file, document, deployment, or link.

Args:
    title: Short user-facing title.
    body: The message the user should read.
    requires_response: Set true if Lucent should wait for the user's answer.
    response_prompt: The specific question to show when a response is needed.
    interaction_type: Usually 'handoff', or 'clarification'/'decision' when asking.
    references: Optional related links/artifacts, e.g. workflow, request, URL.
    dedupe_key: Stable key for recurring updates so duplicates collapse.
    user_id: Optional UUID of the user the handoff is addressed to.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.

Returns: JSON including id, status, and url."""
    )
    async def send_handoff(
        title: str,
        body: str,
        requires_response: bool = False,
        response_prompt: str = "",
        references: list[dict] | None = None,
        metadata: dict | None = None,
        dedupe_key: str = "",
        user_id: str = "",
        interaction_type: str = "handoff",
    ) -> str:
        return await _create_handoff_interaction_response(
            title=title,
            body=body,
            interaction_type=interaction_type,
            requires_response=requires_response,
            response_prompt=response_prompt,
            references=references,
            metadata=metadata,
            dedupe_key=dedupe_key,
            user_id=user_id,
            source="daemon",
        )

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List user handoffs visible to the current/effective user.

Use this during daemon follow-up to find user replies to clarification
requests. By default it returns open/waiting/responded items and hides
resolved/dismissed history unless include_resolved=true."""
    )
    async def list_handoffs(
        status: str = "",
        include_resolved: bool = False,
        limit: int = 25,
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.user_interactions import UserInteractionRepository

        pool = await _get_pool()
        repo = UserInteractionRepository(pool)
        try:
            result = await repo.list_interactions(
                org_id=str(org_id),
                user_id=str(user_id),
                status=status or None,
                include_resolved=include_resolved,
                limit=min(max(limit, 1), 100),
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps(result, default=str)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""Get one user handoff with full thread and references.

Use this after list_handoffs shows a responded item. The returned
messages and references are the durable context needed to resume work.

Args:
    interaction_id: ID of the handoff interaction to retrieve.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
"""
    )
    async def get_handoff(interaction_id: str) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.user_interactions import UserInteractionRepository

        pool = await _get_pool()
        repo = UserInteractionRepository(pool)
        detail = await repo.get_interaction(
            interaction_id,
            str(org_id),
            user_id=str(user_id),
        )
        if not detail:
            return json.dumps({"error": "Interaction not found"})
        return json.dumps(detail, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Resolve a user handoff after processing the response.

Use this when the daemon has consumed the user's reply and resumed or closed
the dependent work. It removes the item from active Handoffs while preserving
the thread and references for audit/context.

Args:
    interaction_id: ID of the handoff interaction to resolve.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
"""
    )
    async def resolve_handoff(interaction_id: str, note: str = "") -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})
        from lucent.db.user_interactions import UserInteractionRepository

        pool = await _get_pool()
        repo = UserInteractionRepository(pool)
        detail = await repo.resolve_interaction(
            interaction_id=interaction_id,
            org_id=str(org_id),
            user_id=str(user_id),
            note=note or None,
        )
        if not detail:
            return json.dumps({"error": "Interaction not found"})
        return json.dumps(detail, default=str)

    @mcp.tool(
        description="""Link a memory to a tracked task \u2014 showing which
memories were created, read, or updated during task execution.

This creates the lineage between tasks and the memories they interact with,
visible in the request detail UI.

Args:
    task_id: ID of the task.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    memory_id: ID of the memory that was touched.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    relation: How the memory was used — 'created', 'read', or 'updated'

Returns: JSON confirmation."""
    )
    async def link_task_memory(
        task_id: str,
        memory_id: str,
        relation: str = "created",
    ) -> str:
        # Anti-spoofing V6: require authentication
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        repo = await _get_request_repository()
        task = await repo.get_task(task_id, org_id=str(org_id))
        if not task:
            return json.dumps({"error": "Task not found"})

        memory = await _get_accessible_memory(
            memory_id,
            user_id=user_id,
            org_id=org_id,
            memory_scope=memory_scope,
            is_admin=user_role in ("admin", "owner") and memory_scope is None,
        )
        if not memory:
            return json.dumps({"error": "Memory not found or not accessible"})

        try:
            await repo.link_memory(task_id, memory_id, relation, org_id=str(org_id))
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps({"status": "linked", "task_id": task_id, "memory_id": memory_id})

    @mcp.tool(
        description="""Link a memory to a tracked request \u2014 establishing a relationship
between the request and a memory (typically a goal).

Use this to connect a request to the goal memory that motivated it, or to any other
relevant memory. Linked memories are shown in the request detail UI and are included
in the post-completion review task for update.

Args:
    request_id: ID of the request.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    memory_id: ID of the memory to link.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    relation: How the memory relates — 'goal' (default), 'context', or 'reference'

Returns: JSON confirmation."""
    )
    async def link_request_memory(
        request_id: str,
        memory_id: str,
        relation: str = "goal",
    ) -> str:
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        memory = await _get_accessible_memory(
            memory_id,
            user_id=user_id,
            org_id=org_id,
            memory_scope=memory_scope,
            is_admin=user_role in ("admin", "owner") and memory_scope is None,
        )
        if not memory:
            return json.dumps({"error": "Memory not found or not accessible"})

        repo = await _get_request_repository()
        result = await repo.link_request_memory(
            request_id, memory_id, relation, org_id=str(org_id),
        )
        if result is None:
            # Either the request didn't exist OR the link already existed.
            # Both are non-error outcomes for the caller; surface as success.
            return json.dumps({
                "status": "linked",
                "request_id": request_id,
                "memory_id": memory_id,
                "relation": relation,
                "note": "Link existed or no-op.",
            })

        # Duplicate detected: the DB layer refused the link because another
        # OPEN request already targets this same goal AND milestone. The link
        # was not inserted. A refusal must be NON-DESTRUCTIVE — do NOT cancel
        # or otherwise mutate the caller's request (creating-then-cancelling
        # leaks orphan rows and cancelled tasks). Return the documented skip
        # contract so the caller reuses the existing request instead.
        if isinstance(result, dict) and "duplicate_of" in result:
            existing_id = result["duplicate_of"]
            return json.dumps({
                "status": "skipped",
                "reason": result.get("reason") or "duplicate_goal_milestone",
                "existing_request_id": existing_id,
                "existing_title": result.get("existing_title"),
                "existing_status": result.get("existing_status"),
                "note": (
                    "STOP. An open request already targets this exact goal "
                    f"milestone ({existing_id}). Nothing was created or "
                    "cancelled. Use the existing request instead — do NOT "
                    "create more tasks for it."
                ),
            })

        # Goal-state refusal: the linked goal is completed/abandoned, has no
        # active milestones, or the request title doesn't match an active
        # milestone. Auto-cancel the request — it never should have been
        # created in the first place. This is the late-link symmetric guard
        # for the create_request goal-state checks.
        if isinstance(result, dict) and result.get("refused"):
            try:
                await repo.update_request_status(
                    request_id, "cancelled", org_id=str(org_id)
                )
            except Exception as e:
                logger.warning(
                    "Failed to auto-cancel request %s after goal-state "
                    "refusal: %s",
                    request_id, e,
                )
            return json.dumps({
                "status": "refused",
                "request_id": request_id,
                "cancelled": True,
                "memory_id": memory_id,
                "goal_id": result.get("goal_id"),
                "reason": result.get("reason"),
                "detail": result.get("detail", ""),
                "note": (
                    "STOP. The link was refused and the request has been "
                    "auto-cancelled. The linked goal is in a state that "
                    "should not produce new work (completed, abandoned, "
                    "all milestones done, or wrong-milestone label). Use "
                    "list_planning_targets() to discover goals that "
                    "actually have work to do."
                ),
            })

        return json.dumps({
            "status": "linked",
            "request_id": request_id,
            "memory_id": memory_id,
            "relation": relation,
        })

    @mcp.tool(
        description="""Get the details of a tracked request including its
task tree, events, memory links, and review history.

Per-task ``result`` output text is elided when the full payload would exceed
one transport frame. The response is then self-describing: it carries
``result_text_bounded``, ``result_bytes_original``/``result_bytes_returned``
and ``result_truncated_task_ids``, and each elided task carries
``result_truncated``, ``result_bytes`` and a ``result_full_fetch`` call naming
exactly how to read that task's output in full. Status, placement, the event
timeline, memory links and the review count are always complete.

Args:
    request_id: ID of the request.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    full_result_task_ids: Optional task ids whose untruncated ``result`` text
        must be returned in this call. Ask for the specific tasks whose output
        you actually need — one call per task if the output is large. The
        combined full text is bounded, and exceeding that bound raises a named
        error naming the sizes rather than returning a transport failure.
        Omit it to read the bounded excerpts.

Returns: JSON with request details, task breakdown, events timeline, memory links, and reviews."""
    )
    async def get_request_details(
        request_id: str,
        full_result_task_ids: list[str] | None = None,
    ) -> str:
        user_id, org_id, user_role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        if not user_id:
            return json.dumps({"error": "No user context"})

        # Validate before the repository turns it into a bare ValueError.
        request_id = _require_uuid_argument("request_id", request_id)
        full_ids = [
            _require_uuid_argument("full_result_task_ids[]", task_id)
            for task_id in (full_result_task_ids or [])
        ]

        repo = await _get_request_repository()
        req = await repo.get_request_with_tasks(
            request_id,
            str(org_id),
            **_request_visibility_args(user_id, user_role, memory_scope),
        )
        if not req:
            # Echo the id so an invented or mistyped value is visible, and say
            # plainly that invisibility covers both "no such request" and
            # "another scope" without revealing which. An out-of-scope id must
            # not disclose that the row exists.
            return json.dumps({
                "error": (
                    f"Request not found: {request_id}. No request with this id "
                    "is visible to you. It may not exist, or it may belong to "
                    "a different user or organization."
                ),
                "request_id": request_id,
            })

        memory_access = await _memory_access_service(
            is_admin=user_role in ("admin", "owner") and memory_scope is None,
            organization_id=str(org_id) if org_id else None,
        )
        req = await memory_access.filter_request_detail_memory_links(
            req,
            user_id=user_id,
            organization_id=org_id,
            memory_scope=memory_scope,
        )

        # Include review history
        from lucent.db.reviews import ReviewRepository

        pool = await _get_pool()
        review_repo = ReviewRepository(pool)
        reviews = await review_repo.get_reviews_for_request(request_id, str(org_id))
        req["reviews"] = reviews

        if full_ids:
            task_ids = {str(task.get("id")) for task in req.get("tasks") or []}
            unknown = [task_id for task_id in full_ids if task_id not in task_ids]
            if unknown:
                raise ToolError(
                    "full_result_task_ids names task(s) that are not tasks of "
                    f"request {request_id}: {', '.join(unknown)}. Use the "
                    "36-character task ids from this request's task tree (the "
                    "``id`` field of each task) — not a request or output id."
                )

        # A detail response must always fit one transport frame. Only per-task
        # result text is bounded; the tree, events, links and review count are
        # preserved, and every elision is reported on the response itself.
        req = _bound_request_detail(req, full_task_ids=set(full_ids))

        return json.dumps(req, default=_detail_json_default)

    @mcp.tool(
        annotations=MUTATING,
        description="""Update a request's lifecycle status.

Use `cancelled` to stop stale or unwanted work while retaining its activity
history. You may update only requests you own; admins, owners, and unscoped
daemon execution may also update visible system work.

Args:
    request_id: ID of the request whose status is updated.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
"""
    )
    async def update_request_status(request_id: str, status: str) -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        repo = await _get_request_repository()
        request = await _get_mutable_request(
            repo,
            request_id,
            user_id=user_id,
            org_id=org_id,
            role=role,
            memory_scope=memory_scope,
        )
        if not request:
            return json.dumps({"error": "Request not found or not editable"})
        try:
            updated = await repo.update_request_status(
                request_id, status, org_id=str(org_id)
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps(updated, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Change who owns decomposition of a request.

'planner' (default) — the daemon's background composer turns the request into
tasks. Use this only while the request still has no tasks.

'author' — decomposition is owned by whoever wrote the task list. The composer
will never add tasks. Use this after you have planned the work yourself, when
you plan to add tasks incrementally with create_task, or to protect a partial
plan from being overwritten by a competing breakdown.

Changing a request that already has tasks to 'planner' is refused: the composer
would add a second, conflicting plan on top of the existing one.

Args:
    request_id: ID of the request.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    decomposition_mode: 'planner' or 'author'.

Returns: JSON with the request's id, decomposition_mode, and task count."""
    )
    async def update_request_decomposition(
        request_id: str,
        decomposition_mode: str,
    ) -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        if decomposition_mode not in VALID_DECOMPOSITION_MODES:
            valid = ", ".join(sorted(VALID_DECOMPOSITION_MODES))
            return json.dumps(
                {
                    "error": (
                        f"Invalid decomposition_mode '{decomposition_mode}'. "
                        f"Must be one of: {valid}."
                    )
                }
            )
        repo = await _get_request_repository()
        request = await _get_mutable_request(
            repo,
            request_id,
            user_id=user_id,
            org_id=org_id,
            role=role,
            memory_scope=memory_scope,
        )
        if not request:
            return json.dumps({"error": "Request not found or not editable"})
        tasks = await repo.list_tasks(request_id, org_id=str(org_id), limit=1)
        task_count = int(tasks.get("total_count") or 0) if isinstance(tasks, dict) else 0
        if decomposition_mode == DECOMPOSITION_MODE_PLANNER and task_count > 0:
            return json.dumps(
                {
                    "error": (
                        f"Request already has {task_count} task(s). Switching it "
                        "to 'planner' would let the background composer add a "
                        "second, conflicting breakdown. Keep it 'author' and add "
                        "tasks yourself."
                    )
                }
            )
        try:
            updated = await repo.update_request_decomposition_mode(
                request_id, decomposition_mode, org_id=str(org_id)
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if not updated:
            return json.dumps({"error": "Request not found"})
        return json.dumps(
            {
                "id": str(updated["id"]),
                "decomposition_mode": updated.get("decomposition_mode"),
                "task_count": task_count,
            }
        )

    @mcp.tool(
        annotations=MUTATING,
        description="""Update the title, description, or engine backend of an inactive task.

Tasks that are claimed, running, or completed cannot be edited. You may edit
only tasks belonging to requests you are allowed to update.

Args:
    task_id: ID of the task to edit.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    title: New title (optional).
    description: New description (optional).
    backend_id: Pin a coding-engine backend (see list_engines) to run this task.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    clear_backend: Set true to remove a pinned backend and use default routing.
"""
    )
    async def update_task(
        task_id: str,
        title: str | None = None,
        description: str | None = None,
        backend_id: str | None = None,
        clear_backend: bool = False,
    ) -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        if title is not None and not title.strip():
            return json.dumps({"error": "title cannot be blank"})
        if title is None and description is None and not backend_id and not clear_backend:
            return json.dumps(
                {"error": "Provide title, description, backend_id, or clear_backend to update"}
            )
        repo = await _get_request_repository()
        pair = await _get_mutable_task(
            repo,
            task_id,
            user_id=user_id,
            org_id=org_id,
            role=role,
            memory_scope=memory_scope,
        )
        if not pair:
            return json.dumps({"error": "Task not found or not editable"})
        task, _request = pair
        if task.get("status") in repo._NON_EDITABLE_TASK_STATUSES:
            return json.dumps({"error": "Task is running or completed and cannot be edited"})
        if backend_id and not clear_backend:
            from lucent.llm.backend_selection import validate_backend_selection

            backend_error = await validate_backend_selection(
                await _get_pool(), backend_id, org_id=str(org_id), model_id=task.get("model")
            )
            if backend_error:
                return json.dumps({"error": backend_error})
        updated = await repo.update_pending_task(
            task_id,
            str(org_id),
            title=title.strip() if title is not None else None,
            description=description,
            backend_id=backend_id if not clear_backend else None,
            clear_backend=clear_backend,
        )
        if not updated:
            return json.dumps({"error": "Task could not be updated"})
        return json.dumps(updated, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Retry a failed task owned by an accessible request.

Args:
    task_id: ID of the task to retry.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
"""
    )
    async def retry_task(task_id: str) -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        repo = await _get_request_repository()
        pair = await _get_mutable_task(
            repo,
            task_id,
            user_id=user_id,
            org_id=org_id,
            role=role,
            memory_scope=memory_scope,
        )
        if not pair:
            return json.dumps({"error": "Task not found or not editable"})
        updated = await repo.retry_task(task_id, org_id=str(org_id))
        if not updated:
            return json.dumps({"error": "Task is not in failed state"})
        return json.dumps(updated, default=str)

    @mcp.tool(
        annotations=MUTATING,
        description="""Cancel a task and stop it if it is already running.

An inactive task (pending, planned, failed, needs_review) is cancelled
immediately and stays in the request's audit history.

A task that is already claimed or running cannot be cancelled by a single
database write — the daemon session executing it owns the claim. Instead this
records a cancel request, wakes that daemon instance, and the session is
interrupted; the response carries `cancel_requested: true` and the task moves
to 'cancelled' moments later. Report that as "stopping" rather than "stopped".

Cancelling a task never touches sibling tasks or other requests. To stop all
work in a request, cancel the request instead (update_request_status with
'cancelled'), which interrupts every running task in it.

Args:
    task_id: ID of the task to cancel.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
"""
    )
    async def cancel_task(task_id: str) -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        repo = await _get_request_repository()
        pair = await _get_mutable_task(
            repo,
            task_id,
            user_id=user_id,
            org_id=org_id,
            role=role,
            memory_scope=memory_scope,
        )
        if not pair:
            return json.dumps({"error": "Task not found or not editable"})
        updated = await repo.cancel_task(
            task_id, org_id=str(org_id), requested_by=str(user_id) if user_id else None
        )
        if not updated:
            return json.dumps({"error": "Task is already completed, cancelled, or stopping"})
        cancel_requested = bool(updated.get("cancel_requested_at"))
        return json.dumps(
            {
                **{k: (str(v) if isinstance(v, UUID) else v) for k, v in updated.items()},
                "cancel_requested": cancel_requested,
                "status": updated.get("status"),
                "note": (
                    "Cancellation requested. The running session is being "
                    "interrupted and the task will settle as 'cancelled'."
                    if cancel_requested
                    else "Task cancelled."
                ),
            },
            default=str,
        )

    @mcp.tool(
        description="""List pending requests \u2014 top-level work items
waiting to be planned or executed.

Returns requests with status 'pending', including how many tasks each has.
Requests with 0 tasks need to be broken into tasks before they can be dispatched.
Use this during cognitive cycles to discover new work."""
    )
    async def list_pending_requests() -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        repo = await _get_request_repository()
        requests = await repo.list_pending_requests(
            str(org_id),
            **_request_visibility_args(user_id, role, memory_scope),
        )

        def serialize(obj):
            if hasattr(obj, "isoformat"):
                return obj.isoformat()
            if isinstance(obj, UUID):
                return str(obj)
            return str(obj)

        return json.dumps(requests, default=serialize)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List all active (non-completed) work \
— requests and their task status summaries.

Returns requests in pending/in_progress/planned status along with task counts
broken down by status (pending, running, completed, failed). Use this during
cognitive cycles to understand what's already being worked on BEFORE creating
new requests. This prevents duplicate work items."""
    )
    async def list_active_work() -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        repo = await _get_request_repository()
        work = await repo.list_active_work(
            str(org_id),
            **_request_visibility_args(user_id, role, memory_scope),
        )

        def serialize(obj):
            if hasattr(obj, "isoformat"):
                return obj.isoformat()
            if isinstance(obj, UUID):
                return str(obj)
            return str(obj)

        return json.dumps(work, default=serialize)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List goals that have actual plannable work right now.

This is the canonical "what should the planner work on" view. It applies all
the rules the planner used to have to reason about by hand:

  - Goal must be active (metadata.status='active' or missing)
  - Goal must have at least one milestone with status='active', OR no
    milestones array at all (open-ended goals)
  - Goal must NOT already have an open request advancing ANY of its
    active milestones (coverage is goal-level, so a request filed against
    M6 also covers M1; a whole-goal request covers only an open-ended goal)

For each plannable goal, the FIRST active milestone is computed for you and
returned in 'next_milestone_index' / 'next_milestone_description'. The
'suggested_title' field is pre-formatted in the canonical 'M<N>:' convention
the planner is required to use — copy it verbatim into create_request().

Use this INSTEAD of search_memories(type='goal') + manual milestone reasoning.
Goals not in this list are not plannable; do not invent work for them.

Args:
    user_id: Explicit UUID to scope to one user's goals (the per-user
        cognitive fan-out passes this). Omit to scope to YOUR OWN goals.
        Org-wide planning targets are a daemon path, not exposed here.
            IDs are 36-character UUIDs and are always returned in full. Pass the value
            verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
            and never rebuild it from memory of a previous turn. If you only have a short
            form, re-read the record that owns the id.
    limit: Maximum goals to return (default 50).
    include_rejection_signal: When true, return an object instead of a bare
        list: {"targets": [...], "rejection_processing_count": N}. N counts
        this user's requests sitting in rejection_processing — real pending
        work that is not a goal milestone. The cognitive-planning gate
        declares only this tool, so this is the one call it can use to see
        that class of work.

Returns: JSON list of {goal_id, goal_title, next_milestone_index,
    next_milestone_description, suggested_title, total_milestones,
    active_milestone_indexes, completed_milestone_count} — or, with
    include_rejection_signal, {"targets": [...],
    "rejection_processing_count": N}.
    """
    )
    async def list_planning_targets(
        user_id: str = "",
        limit: int = 50,
        include_rejection_signal: bool = False,
    ) -> str:
        caller_user_id, org_id, _, _, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        # Members see only their own plannable goals; the listing is scoped to
        # the caller unless an explicit user_id overrides (per-user fan-out).
        effective_user_id = user_id or (str(caller_user_id) if caller_user_id else "")
        if not effective_user_id:
            return json.dumps({"error": "User context required"})

        repo = await _get_request_repository()
        targets = await repo.list_planning_targets(
            str(org_id),
            user_id=effective_user_id,
            limit=limit,
        )
        if include_rejection_signal:
            rejection_count = await repo.count_rejection_processing(
                str(org_id), user_id=effective_user_id
            )
            return json.dumps(
                {
                    "targets": targets,
                    "rejection_processing_count": rejection_count,
                }
            )
        return json.dumps(targets)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List available LLM models for task assignment.

Use this to choose a model when creating tasks. Returns all available models
with their categories, capabilities, provider, the engines each model can run
on, a flat ``execution_targets`` list (model + engine + backend_id) that is the
easiest way to assign work, and a ``decision_models`` list for decision-step
tasks. Default models should be used whenever there is no clear reason to pick
a specialized model. Some models also expose selectable
reasoning_efforts; use the provider default unless the task clearly benefits
from lower latency or deeper reasoning.

Args:
    category: Optional filter — one of: general, fast, reasoning, agentic, visual,
        decision
    agent_type: Optional agent type to also return the recommended model for
        (code, research, memory, reflection, documentation, planning, review, fast, agentic)

Returns: JSON with list of models, the default model, and if agent_type is
provided, the recommended model plus a selection reason."""
    )
    async def list_available_models(
        category: str | None = None,
        agent_type: str | None = None,
    ) -> str:
        from lucent.model_registry import (
            get_default_model_id,
            get_model,
            list_models,
            select_model_for_task,
        )

        user_id, org_id, _, _, _ = await _get_current_user_context()
        if user_id and org_id:
            from lucent.db import UserRepository
            from lucent.db.models import ModelRepository, get_authorized_models_pool

            effective_user = await UserRepository(await _get_pool()).get_by_id(user_id)
            if not effective_user or str(effective_user["organization_id"]) != str(org_id):
                return json.dumps({"error": "No user context"})
            model_pool = await get_authorized_models_pool(
                await _get_pool(),
                {"id": str(user_id), "organization_id": str(org_id)},
            )
            rows = (
                await ModelRepository(model_pool).list_models_accessible_by(
                    str(user_id),
                    str(org_id),
                )
            )["items"]
            models = [model for row in rows if (model := get_model(row["id"]))]
            if category:
                models = [model for model in models if model.category == category]
        else:
            models = list_models(category=category)
        default_model = get_default_model_id(models) if models else None
        from lucent.llm.backend_selection import model_execution_catalog
        from lucent.settings import llm_engine_name

        catalog = await model_execution_catalog(
            await _get_pool(),
            org_id=str(org_id) if org_id else None,
            models=models,
            configured_default=llm_engine_name(),
        )
        result: dict = {
            "default_model": default_model,
            "guidance": (
                "Use the default_model unless the task has a clear need for a "
                "specialized category such as fast, reasoning, agentic, or visual. "
                "Every model carries its provider, a default_engine, and the "
                "engines it can run on. To choose an execution target, pick a "
                "row from execution_targets (model + engine + backend_id); pass "
                "its model and backend_id to create_task. Omitting engine/backend "
                "uses the model's default_engine. A local model (e.g. Ollama) "
                "needs a configured backend to run on a coding engine — a model "
                "name alone routes to the provider's default engine. Models "
                "with decision_model=true have no execution_targets — never "
                "choose them for normal task work. For a decision step, choose "
                "an id from decision_models (or omit the model and the daemon "
                "selects an available decision model), set agent_type "
                "'decision-step', and pass decision_config with the named "
                "choice/noul/score questions and an optional threshold_policy. "
                "Decision models never appear in execution_targets. "
                "daemon-dispatched tasks require tool-capable models, because "
                "agents receive MCP tools for memory/request operations. Only "
                "choose from enabled "
                "models in this list. If a model includes reasoning_efforts, "
                "omit reasoning_effort for provider default, choose low/minimal "
                "for cheap simple work, and high/xhigh/max only for hard "
                "analysis where extra latency and cost are justified."
            ),
            "provider_engine_map": catalog["provider_engine_map"],
            "models": catalog["models"],
            "execution_targets": catalog["execution_targets"],
            "decision_models": catalog["decision_models"],
        }
        if agent_type and models:
            selection = select_model_for_task(
                agent_type=agent_type,
                models=models,
                require_tools=True,
            )
            result["recommended"] = selection.model_id
            result["recommendation"] = {
                "model": selection.model_id,
                "reason": selection.reason,
                "source": selection.source,
                "default_model": selection.default_model_id,
                "requested_category": selection.requested_category,
                "alternatives": selection.alternatives,
            }
        return json.dumps(result)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List coding engines and the backends a task can run on.

Coding engines (GitHub Copilot, Claude Code, OpenAI Codex) run agent work with
their own tools and models; everything else runs through the general LLM layer.
Each engine has zero or more configured backends — pass a backend's ``id`` as
``backend_id`` to ``create_request`` or ``create_task`` to run that work on the
engine, optionally against a local model server (e.g. Ollama).

IMPORTANT: a local Ollama model has its own engine/backend binding (normally
``engine="langchain"``). Naming that model without ``backend_id`` runs it on
LangChain, NOT on Claude Code/Codex/Copilot. To run a local model on a coding
engine you MUST pin the engine's backend and choose a model from that backend.

Returns JSON: ``provider_engine_map`` (the controlled provider→engines map) and
engines with availability, ``supported_providers``, and configured backends.
Each backend carries ``id``, ``name``, ``provider``, ``provider_supported``,
``enabled``, ``default_model`` and ``models``; each model carries its own
``engine``/``backend_id`` binding plus ``supports_tools``. Prefer enabled
backends with a ``default_model`` or a known model id."""
    )
    async def list_engines() -> str:
        from lucent.llm.backend_selection import engine_catalog
        from lucent.llm.engine_registry import provider_engine_map
        from lucent.settings import llm_engine_name

        _, org_id, _, _, _ = await _get_current_user_context()
        catalog = await engine_catalog(
            await _get_pool(), org_id=str(org_id) if org_id else None
        )
        return json.dumps(
            {
                "provider_engine_map": provider_engine_map(
                    configured_default=llm_engine_name()
                ),
                "engines": catalog,
                "guidance": (
                    "Pass a backend id to create_task(backend_id=...) to run a task on that "
                    "engine. Each backend lists the models it can run (its ``models``) and an "
                    "optional ``default_model``; set the task's ``model`` to one of those. A "
                    "backend whose provider is a local server (e.g. Ollama) runs that server's "
                    "models. Without a backend a task uses default routing. Prefer "
                    "list_available_models' execution_targets when choosing model + engine."
                ),
            }
        )

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List the task execution kinds and their config contracts.

Call this before creating a non-standard task. Each entry describes one kind's
config field/schema, examples, model/agent/backend requirements, and
capabilities (sandbox, output contract). ``agent_type`` is *who* does the work
and only applies to the ``agent``/``decision``/``fusion`` kinds; ``task_kind`` +
``execution_config`` are *how* it executes and are the forward-compatible form.
The ``script`` kind executes a program in an approved sandbox template and
requires ``sandbox_template_id``.

Returns JSON with ``kinds`` (schemas + examples + availability) and guidance."""
    )
    async def list_task_kinds() -> str:
        from lucent.db.models import decision_models_available_for_user
        from lucent.task_kinds import task_kind_catalog

        user_id, org_id, user_role, _, _ = await _get_current_user_context()
        kinds = task_kind_catalog()
        if user_id and org_id:
            available_decision_models = await decision_models_available_for_user(
                await _get_pool(),
                user_id=str(user_id),
                org_id=str(org_id),
                requester_role=user_role,
            )
            for kind in kinds:
                if kind["kind"] == "decision":
                    kind["availability"] = {
                        "available": bool(available_decision_models),
                        "decision_models": available_decision_models,
                    }
        return json.dumps(
            {
                "version": 1,
                "kinds": kinds,
                "guidance": (
                    "Choose a kind first, then its config. Pass task_kind and "
                    "execution_config to create_task for non-agent kinds. For "
                    "agent tasks use agent_type from list_agent_definitions plus "
                    "model/backend_id from list_available_models. decision_config/"
                    "fusion_config remain accepted aliases for the decision/"
                    "fusion kinds. Do not send fields belonging to another kind."
                ),
            }
        )

    @mcp.tool(
        description="""List pending tracked tasks in the queue.

Returns only tasks ready for the daemon to claim now, ordered by sequence order.
Tasks blocked by approval or an earlier sequence stage are omitted; use
`list_queued_tasks` to inspect the full pending/planned backlog."""
    )
    async def list_pending_tasks() -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        repo = await _get_request_repository()
        tasks = await repo.list_pending_tasks(
            str(org_id),
            **_request_visibility_args(user_id, role, memory_scope),
        )

        def serialize(obj):
            if hasattr(obj, "isoformat"):
                return obj.isoformat()
            if isinstance(obj, UUID):
                return str(obj)
            return str(obj)

        return json.dumps(tasks, default=serialize)

    @mcp.tool(
        annotations=READ_ONLY,
        description="""List every queued task visible to you.

Queued means the task status is `pending` or `planned`; this includes tasks
waiting for request approval or for earlier sequence stages. Each result
includes its parent request status and approval state. Use
`list_pending_tasks` when you need only work ready to run now."""
    )
    async def list_queued_tasks() -> str:
        user_id, org_id, role, memory_scope, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})
        repo = await _get_request_repository()
        tasks = await repo.list_queued_tasks(
            str(org_id),
            **_request_visibility_args(user_id, role, memory_scope),
        )
        return json.dumps(tasks, default=str)

    @mcp.tool(
        description="""Close out a rejected request after the feedback loop has been processed.

This is the ONLY MCP-exposed status transition for requests. It is intentionally
narrow: it can only move a request from `rejection_processing` to `cancelled`,
and only when the caller is the request's owner. It cannot approve, reject, or
otherwise change request state.

Use this AFTER you have:
1. Read the rejection reason on the request,
2. Updated the linked goal memory (or memories) with the feedback, and
3. Tagged the related feedback memory as `feedback-processed`.

Calling this closes the rejection feedback loop so the request stops appearing
in the daemon's `rejection_processing` queue. Without this call, rejected
requests remain unprocessed forever.

Args:
    request_id: UUID of the request currently in `rejection_processing` state.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    note: Optional short note describing what was done with the feedback.

Returns: JSON with the updated request, or an error if the request is not in
    `rejection_processing` or is not owned by the caller."""
    )
    async def mark_rejection_processed(
        request_id: str,
        note: str = "",
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not user_id:
            return json.dumps({"error": "Authentication required"})
        if not org_id:
            return json.dumps({"error": "No organization context"})

        repo = await _get_request_repository()
        existing = await repo.get_request(request_id, str(org_id))
        if not existing:
            return json.dumps({"error": f"Request {request_id} not found"})
        if str(existing.get("created_by")) != str(user_id):
            return json.dumps(
                {
                    "error": (
                        "Only the request's owner may close out a rejected "
                        "request. The owner is the user the request was created "
                        "on behalf of."
                    )
                }
            )
        if existing.get("status") != "rejection_processing":
            return json.dumps(
                {
                    "error": (
                        f"Request is in status {existing.get('status')!r}, not "
                        "'rejection_processing'. This tool only closes out "
                        "requests that have already been rejected by the user."
                    )
                }
            )

        try:
            updated = await repo.update_request_status(
                request_id, "cancelled", org_id=str(org_id)
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if not updated:
            return json.dumps({"error": "Failed to update request"})

        return json.dumps(
            {
                "id": str(updated["id"]),
                "status": updated["status"],
                "note": note or "feedback processed",
            }
        )

    @mcp.tool(
        description="""Create a review for a request or task.

This MCP tool is informational-only and cannot approve/reject requests.
Final approval decisions must go through the authenticated REST API, which
applies transactional status transitions and follow-up side effects.

Args:
    request_id: UUID of the request being reviewed.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    status: Reserved for compatibility. MCP rejects approval/rejection decisions.
    task_id: Optional UUID of the specific task being reviewed.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    comments: Optional review comments/feedback (max 10,000 chars)
    source: Origin of the review — 'human', 'daemon', or 'agent' (default: 'agent')

Returns: JSON error for approval/rejection attempts from MCP."""
    )
    async def create_review(
        request_id: str,
        status: str,
        task_id: str | None = None,
        comments: str | None = None,
        source: str = "agent",
    ) -> str:
        user_id, org_id, _, _, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        if source not in ("human", "daemon", "agent"):
            return json.dumps(
                {"error": "source must be one of: 'human', 'daemon', 'agent'"}
            )

        try:
            req_repo = await _get_request_repository()
            request = await req_repo.get_request(request_id, str(org_id))
            if not request:
                return json.dumps({"error": "Request not found"})

            # Prevent request creators from reviewing their own request.
            request_creator = request.get("created_by")
            if request_creator and user_id and str(request_creator) == str(user_id):
                return json.dumps(
                    {"error": "Request creators cannot review their own requests"}
                )

            if task_id:
                task = await req_repo.get_task(task_id, str(org_id))
                if not task:
                    return json.dumps({"error": "Task not found"})
                if str(task.get("request_id")) != request_id:
                    return json.dumps(
                        {"error": "Task does not belong to the specified request"}
                    )

            if comments and len(comments) > 10000:
                return json.dumps({"error": "comments must be at most 10000 characters"})

            # MCP tools are agent-originated and do not perform request status
            # transitions/follow-up side effects. Reject approval/rejection decisions
            # so agents cannot unilaterally move requests through lifecycle states.
            if status in ("approved", "rejected"):
                return json.dumps(
                    {
                        "error": (
                            "MCP create_review cannot submit 'approved' or 'rejected' "
                            "decisions; use the REST API /api/reviews"
                        )
                    }
                )
            return json.dumps(
                {
                    "error": (
                        "status must be 'approved' or 'rejected' "
                        "(REST API only; MCP is informational-only)"
                    )
                }
            )
        except Exception:
            return json.dumps({"error": "Failed to create review"})

    @mcp.tool(
        description="""List reviews with optional filters.

Query reviews by request, task, status, or source. Returns paginated results.

Args:
    request_id: Optional — filter to reviews for a specific request.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    task_id: Optional — filter to reviews for a specific task.
        IDs are 36-character UUIDs and are always returned in full. Pass the value
        verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,
        and never rebuild it from memory of a previous turn. If you only have a short
        form, re-read the record that owns the id.
    status: Optional — 'approved' or 'rejected'
    source: Optional — 'human', 'daemon', or 'agent'
    limit: Max results (default 25, max 100)
    offset: Pagination offset (default 0)

Returns: JSON with paginated review list."""
    )
    async def list_reviews(
        request_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
        source: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> str:
        _, org_id, _, _, _ = await _get_current_user_context()
        if not org_id:
            return json.dumps({"error": "No organization context"})

        from lucent.db.reviews import ReviewRepository

        pool = await _get_pool()
        repo = ReviewRepository(pool)
        result = await repo.list_reviews(
            str(org_id),
            request_id=request_id,
            task_id=task_id,
            status=status,
            source=source,
            limit=min(limit, 100),
            offset=offset,
        )

        def serialize(obj):
            if hasattr(obj, "isoformat"):
                return obj.isoformat()
            if isinstance(obj, UUID):
                return str(obj)
            return str(obj)

        return json.dumps(result, default=serialize)
