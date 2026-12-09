"""API router for agent, skill, and MCP server definitions.

Provides CRUD endpoints and approval workflow for managing definitions.
Agents can be granted access to specific skills and MCP servers.
"""

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from lucent.access_control import AccessControlService
from lucent.api.deps import AdminUser, AuthenticatedUser
from lucent.db import DefinitionRepository, get_pool
from lucent.db.audit import AuditRepository
from lucent.db.definitions import BuiltInProtectionError
from lucent.rbac import Role, is_admin_role
from lucent.security import scan_content_for_injection
from lucent.services.mcp_discovery import (
    MCPDiscoveryError,
    discover_mcp_tools,
    get_tools_cached,
)
from lucent.services.proposal_review import (
    ProposalRejectionForbiddenError,
    ProposalRejectionNotFoundError,
    ProposalRejectionValidationError,
)
from lucent.services.proposal_review import (
    reject_proposal as reject_definition_proposal,
)
from lucent.settings import (
    custom_tooling_enabled,
    hook_admin_approval_required,
    managed_tool_admin_approval_required,
)
from lucent.url_validation import SSRFError, validate_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/definitions", tags=["definitions"])

HookTriggerEvent = Literal[
    "tool_call",
    "before_model_call",
    "after_model_call",
    "before_tool_call",
    "after_tool_call",
]


def _validate_user_definition_create(status_value: str, scope_value: str) -> None:
    if status_value != "proposed" or scope_value != "instance":
        raise HTTPException(
            403,
            "Definitions created through the API must start as proposed instance definitions",
        )


def _tool_config_strings(config: Any, *, _depth: int = 0) -> list[str]:
    """Every string a declarative tool would expose to a model.

    Request templates, headers, and a builtin's options are all model-visible: an
    injected instruction in a header value is read by the same context that reads
    the description. Scanning only ``source_code`` left those unscanned.
    """
    if _depth > 8:
        return []
    if isinstance(config, str):
        return [config]
    if isinstance(config, dict):
        out: list[str] = []
        for key, value in config.items():
            out.append(str(key))
            out.extend(_tool_config_strings(value, _depth=_depth + 1))
        return out
    if isinstance(config, (list, tuple)):
        out = []
        for item in config:
            out.extend(_tool_config_strings(item, _depth=_depth + 1))
        return out
    return []


def _require_admin_for_stdio(
    user: AuthenticatedUser,
    server_type: str | None,
    command: str | None = None,
) -> None:
    if (server_type == "stdio" or command is not None) and user.role < Role.ADMIN:
        raise HTTPException(403, "Stdio MCP servers require admin or owner role")


async def _can_manage(
    pool, user: AuthenticatedUser, definition_type: str, definition_id: str
) -> bool:
    """Management gate for definitions: admin/owner role OR can_modify.

    Management surfaces keep the legacy admin/owner org-wide path — access is
    not clearance-driven here. Only members,
    owners of the resource, and group admins fall through to ``can_modify``.
    """
    if is_admin_role(user.role.value):
        return True
    acl = AccessControlService(pool)
    return await acl.can_modify(
        str(user.id), definition_type, definition_id, str(user.organization_id)
    )


async def _require_definition_approval_access(
    pool,
    user: AuthenticatedUser,
    definition_type: str,
    definition_id: str,
) -> dict:
    """Authorize a definition owner or the administrator performing final approval."""
    org_id = str(user.organization_id)
    if not await _can_manage(pool, user, definition_type, definition_id):
        raise HTTPException(404, "Definition not found")
    repo = DefinitionRepository(pool)
    getters = {
        "agent": repo.get_agent,
        "skill": repo.get_skill,
        "hook": repo.get_hook,
        "managed_tool": repo.get_managed_tool,
    }
    definition = await getters[definition_type](definition_id, org_id)
    if not definition:
        raise HTTPException(404, "Definition not found")
    if (
        definition_type in {"hook", "managed_tool"}
        and definition.get("status") == "owner_approved"
        and user.role < Role.ADMIN
    ):
        raise HTTPException(403, "Administrative approval required")
    return definition


# ── Request Models ────────────────────────────────────────────────────────


class CreateAgent(BaseModel):
    name: str = Field(max_length=64)
    description: str | None = None
    content: str
    status: Literal["proposed", "active", "rejected"] = "proposed"
    scope: Literal["instance", "built-in"] = "instance"
    proposal_reason: str | None = None
    proposal_evidence: dict | None = None


class CreateSkill(BaseModel):
    name: str = Field(max_length=64)
    description: str | None = None
    content: str
    status: Literal["proposed", "active", "rejected"] = "proposed"
    scope: Literal["instance", "built-in"] = "instance"
    proposal_reason: str | None = None
    proposal_evidence: dict | None = None


class CreateMCPServer(BaseModel):
    name: str = Field(max_length=64)
    description: str | None = None
    # http = Streamable HTTP (current MCP default); sse = the legacy HTTP+SSE
    # transport many hosted servers still publish; stdio = a local subprocess.
    server_type: Literal["http", "sse", "stdio", "copilot_github"] = "http"
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    headers: dict | None = None
    env_vars: dict[str, str] | None = None
    proposal_reason: str | None = None
    proposal_evidence: dict | None = None


class CreateHook(BaseModel):
    name: str = Field(max_length=64)
    description: str | None = None
    trigger_event: HookTriggerEvent = "before_tool_call"
    action_type: Literal["memory_lookup", "static_context", "command"]
    content: str | None = None
    config: dict | None = None
    status: Literal["proposed", "active", "rejected"] = "proposed"
    scope: Literal["instance", "built-in"] = "instance"
    proposal_reason: str | None = None
    proposal_evidence: dict | None = None


class CreateManagedTool(BaseModel):
    name: str = Field(max_length=64)
    description: str | None = None
    input_schema: dict = Field(default_factory=lambda: {"type": "object", "properties": {}})
    output_schema: dict | None = None
    # Executor kind. `python` needs source_code; the others describe a request
    # (http/openapi) or name a reviewed handler (builtin). Validation and the
    # per-kind requirements live in DefinitionRepository._validate_tool_shape.
    runtime_type: Literal["python", "http", "openapi", "builtin"] = "python"
    source_code: str = ""
    entrypoint: str = Field(default="handler", max_length=128)
    requirements: list[str] = Field(default_factory=list)
    runtime_config: dict = Field(default_factory=dict)
    env_vars: dict[str, str] = Field(default_factory=dict)
    auth_policy: dict = Field(
        default_factory=lambda: {"mode": "agent_grant", "require_user_access": True}
    )
    network_policy: dict = Field(
        default_factory=lambda: {"network_mode": "none", "allowed_hosts": []}
    )
    resource_limits: dict = Field(
        default_factory=lambda: {
            "memory_limit": "512m",
            "cpu_limit": 1.0,
            "disk_limit": "1g",
            "timeout_seconds": 300,
        }
    )
    timeout_seconds: int = Field(default=300, ge=1, le=3600)
    status: Literal["proposed", "active", "rejected"] = "proposed"
    scope: Literal["instance", "built-in"] = "instance"
    proposal_reason: str | None = None
    proposal_evidence: dict | None = None


class UpdateManagedTool(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    description: str | None = None
    input_schema: dict | None = None
    output_schema: dict | None = None
    runtime_type: Literal["python", "http", "openapi", "builtin"] | None = None
    source_code: str | None = None
    entrypoint: str | None = Field(default=None, max_length=128)
    requirements: list[str] | None = None
    runtime_config: dict | None = None
    env_vars: dict[str, str] | None = None
    auth_policy: dict | None = None
    network_policy: dict | None = None
    resource_limits: dict | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)


class RunManagedTool(BaseModel):
    arguments: dict = Field(default_factory=dict)


class UpdateHook(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    description: str | None = None
    trigger_event: HookTriggerEvent | None = None
    action_type: Literal["memory_lookup", "static_context", "command"] | None = None
    content: str | None = None
    config: dict | None = None


class UpdateMCPServer(BaseModel):
    name: str | None = None
    description: str | None = None
    server_type: Literal["http", "sse", "stdio", "copilot_github"] | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    headers: dict | None = None
    env_vars: dict[str, str] | None = None


class GrantAccess(BaseModel):
    target_id: str  # skill_id or mcp_server_id


class CapabilityConsentDecision(BaseModel):
    """One user's approve/decline decision for a capability on an agent."""

    capability_type: str = Field(
        ...,
        pattern=r"^(skill|managed_tool|hook|mcp_server|skills|managed_tools|hooks|mcp_servers|tool|tools|mcp)$",
        description="Capability family",
    )
    capability_id: str = Field(..., min_length=1, description="Capability UUID")
    decision: str = Field(
        ...,
        pattern=r"^(approved|declined)$",
        description="'approved' to enable it for you, 'declined' to keep it off",
    )


class ImportRequest(BaseModel):
    """Request body for importing a definition from an external source."""
    source_type: str = Field(
        ...,
        pattern=r"^(url|github|raw)$",
        description="Import source: 'url', 'github', or 'raw'",
    )
    source: str = Field(
        ...,
        min_length=1,
        max_length=100000,
        description="URL, GitHub path (owner/repo/path), or raw markdown content",
    )
    definition_type: str | None = Field(
        None,
        pattern=r"^(agent|skill)$",
        description="Hint: 'agent' or 'skill'. Auto-detected if not provided.",
    )


# ── Agent Endpoints ──────────────────────────────────────────────────────


@router.get("/agents")
async def list_agents(
    user: AuthenticatedUser,
    status: Literal["proposed", "active", "rejected"] | None = None,
    limit: int = 25,
    offset: int = 0,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    return await repo.list_agents(
        str(user.organization_id),
        status=status,
        limit=min(limit, 200),
        offset=offset,
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )


@router.post("/agents", status_code=201)
async def create_agent(body: CreateAgent, user: AuthenticatedUser):
    _validate_user_definition_create(body.status, body.scope)
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    result = await repo.create_agent(
        name=body.name,
        description=body.description or "",
        content=body.content,
        org_id=str(user.organization_id),
        created_by=str(user.id),
        status=body.status,
        scope=body.scope,
        owner_user_id=str(user.id),
        proposal_reason=body.proposal_reason,
        proposal_evidence=body.proposal_evidence,
    )
    security_flags = scan_content_for_injection(body.content or "")
    if body.description:
        security_flags.extend(scan_content_for_injection(body.description))
    if security_flags:
        logger.warning("Definition '%s' flagged: %s", body.name, security_flags)
        result["security_warnings"] = security_flags
    return result


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    agent = await repo.get_agent(
        agent_id,
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not agent:
        raise HTTPException(404, "Agent not found")
    return agent


@router.patch("/agents/{agent_id}")
async def update_agent(agent_id: str, body: CreateAgent, user: AuthenticatedUser):
    pool = await get_pool()
    if not await _can_manage(pool, user, "agent", agent_id):
        raise HTTPException(404, "Agent not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    try:
        result = await repo.update_agent(
            agent_id,
            str(user.organization_id),
            requester_role=user.role.value,
            name=body.name,
            description=body.description or "",
            content=body.content,
        )
    except BuiltInProtectionError as exc:
        raise HTTPException(403, str(exc))
    if not result:
        raise HTTPException(404, "Agent not found")
    return result


@router.post("/agents/{agent_id}/approve")
async def approve_agent(agent_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "agent", agent_id)
    result = await repo.approve_agent(agent_id, str(user.organization_id), str(user.id))
    if not result:
        raise HTTPException(404, "Agent not found or not in proposed status")
    return result


class RejectDefinitionRequest(BaseModel):
    """Rejection is a decision, so the reviewer's rationale is required."""

    reason: str = Field(..., min_length=1, description="Why the proposal is rejected")

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("A non-empty rejection reason is required")
        return cleaned


@router.post("/proposals/{kind}/{proposal_id}/reject")
async def reject_proposal(
    kind: str, proposal_id: str, payload: RejectDefinitionRequest,
    user: AuthenticatedUser,
):
    """Reject any proposal kind through the same service the MCP tool uses.

    Authorization mirrors approval (admin/owner, or ``can_modify`` on the
    definition; owner-approved hooks/tools and MCP servers additionally need an
    administrator). An unknown or foreign id returns the same 404 as a
    nonexistent one.
    """
    pool = await get_pool()
    try:
        return await reject_definition_proposal(
            pool=pool,
            kind=kind,
            proposal_id=proposal_id,
            reason=payload.reason,
            user_id=user.id,
            org_id=user.organization_id,
            role=user.role,
            memory_scope=user.memory_scope,
        )
    except ProposalRejectionValidationError as exc:
        raise HTTPException(422, str(exc))
    except ProposalRejectionForbiddenError as exc:
        raise HTTPException(403, str(exc))
    except ProposalRejectionNotFoundError as exc:
        raise HTTPException(404, str(exc))


@router.post("/agents/{agent_id}/reject")
async def reject_agent(
    agent_id: str, payload: RejectDefinitionRequest, user: AuthenticatedUser,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "agent", agent_id)
    result = await repo.reject_agent(
        agent_id, str(user.organization_id), str(user.id), reason=payload.reason,
    )
    if not result:
        raise HTTPException(404, "Agent not found or not in proposed status")
    return result


@router.delete("/agents/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, user: AuthenticatedUser):
    if not is_admin_role(user.role.value):
        raise HTTPException(403, "Forbidden: admin or owner role required")
    pool = await get_pool()
    if not await _can_manage(pool, user, "agent", agent_id):
        raise HTTPException(404, "Agent not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    if not await repo.delete_agent(agent_id, str(user.organization_id)):
        raise HTTPException(404, "Agent not found")


# ── Agent Access Grants ─────────────────────────────────────────────
#
# The agent is the structural hub for capability access. Attaching requires
# read clearance on both the agent and the capability (enforced inside
# DefinitionRepository), so a member who can see both may attach. That is
# safe because an attachment no longer takes effect for anyone else
# silently: every other user must approve it for themselves, and detaching
# is limited to the agent owner, the capability owner, or an org admin.

_ATTACH_DENIED_MSG = (
    "You can only attach capabilities you can see to agents you can see"
)
_DETACH_DENIED_MSG = (
    "Only the agent owner, the capability owner, or an organization admin "
    "can detach it"
)


async def _attach_capability(
    *,
    agent_id: str,
    capability_type: str,
    target_id: str,
    user,
) -> dict:
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    from lucent.services.entitlements import CapabilityDisabledError

    try:
        outcome = await repo.grant_capability(
            agent_id=agent_id,
            capability_type=capability_type,
            capability_id=target_id,
            org_id=str(user.organization_id),
            actor_user_id=str(user.id),
        )
    except CapabilityDisabledError as exc:
        # The org's plan does not include this capability; the message names
        # it, and is not a generic Forbidden.
        raise HTTPException(403, str(exc)) from exc
    from lucent.db.definitions import GrantOutcome

    if outcome is GrantOutcome.ALREADY_ATTACHED:
        return {
            "status": "already_attached",
            "warning": (
                "This capability is already attached to this agent by another "
                "user. Approve it for yourself to use it."
            ),
        }
    if outcome is GrantOutcome.DENIED:
        raise HTTPException(403, _ATTACH_DENIED_MSG)
    if outcome is GrantOutcome.FAILED:
        raise HTTPException(400, f"Failed to grant {capability_type}")
    return {"status": "granted"}


async def _detach_capability(
    *,
    agent_id: str,
    capability_type: str,
    target_id: str,
    user,
) -> dict:
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    revoked = await repo.revoke_capability(
        agent_id=agent_id,
        capability_type=capability_type,
        capability_id=target_id,
        org_id=str(user.organization_id),
        user_id=str(user.id),
        user_role=user.role.value,
    )
    if not revoked:
        raise HTTPException(403, _DETACH_DENIED_MSG)
    return {"status": "revoked"}


@router.post("/agents/{agent_id}/skills")
async def grant_skill_to_agent(agent_id: str, body: GrantAccess, user: AuthenticatedUser):
    return await _attach_capability(
        agent_id=agent_id,
        capability_type="skill",
        target_id=body.target_id,
        user=user,
    )

@router.delete("/agents/{agent_id}/skills/{skill_id}")
async def revoke_skill_from_agent(agent_id: str, skill_id: str, user: AuthenticatedUser):
    return await _detach_capability(
        agent_id=agent_id,
        capability_type="skill",
        target_id=skill_id,
        user=user,
    )

@router.post("/agents/{agent_id}/mcp-servers")
async def grant_mcp_to_agent(agent_id: str, body: GrantAccess, user: AuthenticatedUser):
    return await _attach_capability(
        agent_id=agent_id,
        capability_type="mcp_server",
        target_id=body.target_id,
        user=user,
    )

@router.delete("/agents/{agent_id}/mcp-servers/{server_id}")
async def revoke_mcp_from_agent(agent_id: str, server_id: str, user: AuthenticatedUser):
    return await _detach_capability(
        agent_id=agent_id,
        capability_type="mcp_server",
        target_id=server_id,
        user=user,
    )

@router.post("/agents/{agent_id}/hooks")
async def grant_hook_to_agent(agent_id: str, body: GrantAccess, user: AuthenticatedUser):
    return await _attach_capability(
        agent_id=agent_id,
        capability_type="hook",
        target_id=body.target_id,
        user=user,
    )

@router.delete("/agents/{agent_id}/hooks/{hook_id}")
async def revoke_hook_from_agent(agent_id: str, hook_id: str, user: AuthenticatedUser):
    return await _detach_capability(
        agent_id=agent_id,
        capability_type="hook",
        target_id=hook_id,
        user=user,
    )


# ── Skill Endpoints ──────────────────────────────────────────────────────


@router.get("/skills")
async def list_skills(
    user: AuthenticatedUser,
    status: Literal["proposed", "active", "rejected"] | None = None,
    search: str | None = None,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    return await repo.list_skills(
        str(user.organization_id),
        status=status,
        search=search,
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )


@router.post("/skills", status_code=201)
async def create_skill(body: CreateSkill, user: AuthenticatedUser):
    _validate_user_definition_create(body.status, body.scope)
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    result = await repo.create_skill(
        name=body.name,
        description=body.description or "",
        content=body.content,
        org_id=str(user.organization_id),
        created_by=str(user.id),
        status=body.status,
        scope=body.scope,
        owner_user_id=str(user.id),
        proposal_reason=body.proposal_reason,
        proposal_evidence=body.proposal_evidence,
    )
    security_flags = scan_content_for_injection(body.content or "")
    if body.description:
        security_flags.extend(scan_content_for_injection(body.description))
    if security_flags:
        logger.warning("Definition '%s' flagged: %s", body.name, security_flags)
        result["security_warnings"] = security_flags
    return result


@router.get("/skills/{skill_id}")
async def get_skill(skill_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    skill = await repo.get_skill(
        skill_id,
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not skill:
        raise HTTPException(404, "Skill not found")
    return skill


@router.post("/skills/{skill_id}/approve")
async def approve_skill(skill_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "skill", skill_id)
    result = await repo.approve_skill(skill_id, str(user.organization_id), str(user.id))
    if not result:
        raise HTTPException(404, "Skill not found or not in proposed status")
    return result


@router.post("/skills/{skill_id}/reject")
async def reject_skill(
    skill_id: str, payload: RejectDefinitionRequest, user: AuthenticatedUser,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "skill", skill_id)
    result = await repo.reject_skill(
        skill_id, str(user.organization_id), str(user.id), reason=payload.reason,
    )
    if not result:
        raise HTTPException(404, "Skill not found or not in proposed status")
    return result


@router.delete("/skills/{skill_id}", status_code=204)
async def delete_skill(skill_id: str, user: AuthenticatedUser):
    if not is_admin_role(user.role.value):
        raise HTTPException(403, "Forbidden: admin or owner role required")
    pool = await get_pool()
    if not await _can_manage(pool, user, "skill", skill_id):
        raise HTTPException(404, "Skill not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    if not await repo.delete_skill(skill_id, str(user.organization_id)):
        raise HTTPException(404, "Skill not found")


# ── MCP Server Endpoints ─────────────────────────────────────────────────


@router.get("/mcp-servers")
async def list_mcp_servers(
    user: AuthenticatedUser, status: Literal["proposed", "active", "rejected"] | None = None
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    return await repo.list_mcp_servers(
        str(user.organization_id),
        status=status,
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )


@router.post("/mcp-servers", status_code=201)
async def create_mcp_server(body: CreateMCPServer, user: AuthenticatedUser):
    _require_admin_for_stdio(user, body.server_type, body.command)
    # Validate URL against SSRF before persisting.
    if body.server_type == "http" and body.url:
        try:
            validate_url(body.url, purpose="MCP server")
        except SSRFError as exc:
            raise HTTPException(400, str(exc))
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    return await repo.create_mcp_server(
        name=body.name,
        description=body.description or "",
        server_type=body.server_type,
        url=body.url,
        org_id=str(user.organization_id),
        created_by=str(user.id),
        headers=body.headers,
        command=body.command,
        args=body.args,
        env_vars=body.env_vars,
        owner_user_id=str(user.id),
        proposal_reason=body.proposal_reason,
        proposal_evidence=body.proposal_evidence,
    )


@router.post("/mcp-servers/{server_id}/approve")
async def approve_mcp_server(server_id: str, user: AdminUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    result = await repo.approve_mcp_server(server_id, str(user.organization_id), str(user.id))
    if not result:
        raise HTTPException(404, "MCP server not found or not in proposed status")
    return result


@router.patch("/mcp-servers/{server_id}")
async def update_mcp_server(server_id: str, body: UpdateMCPServer, user: AuthenticatedUser):
    # Validate URL against SSRF if the update includes a URL change.
    if body.url is not None:
        effective_type = body.server_type or "http"
        if effective_type == "http":
            try:
                validate_url(body.url, purpose="MCP server")
            except SSRFError as exc:
                raise HTTPException(400, str(exc))
    pool = await get_pool()
    if not await _can_manage(pool, user, "mcp_server", server_id):
        raise HTTPException(404, "MCP server not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    existing = await repo.get_mcp_server(
        server_id,
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not existing:
        raise HTTPException(404, "MCP server not found")
    effective_type = body.server_type or existing.get("server_type")
    _require_admin_for_stdio(user, effective_type, body.command)
    updates = body.model_dump(exclude_none=True)
    try:
        result = await repo.update_mcp_server(
            server_id, str(user.organization_id),
            requester_role=user.role.value, **updates,
        )
    except BuiltInProtectionError as exc:
        raise HTTPException(403, str(exc))
    if not result:
        raise HTTPException(404, "MCP server not found")
    return result


@router.post("/mcp-servers/{server_id}/reject")
async def reject_mcp_server(
    server_id: str, payload: RejectDefinitionRequest, user: AdminUser,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    result = await repo.reject_mcp_server(
        server_id, str(user.organization_id), str(user.id), reason=payload.reason,
    )
    if not result:
        raise HTTPException(404, "MCP server not found or not in proposed status")
    return result


@router.get("/mcp-servers/{server_id}/tools")
async def discover_mcp_server_tools(
    server_id: str,
    user: AuthenticatedUser,
    refresh: bool = False,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    org_id = str(user.organization_id)
    server = await repo.get_mcp_server(
        server_id,
        org_id,
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not server:
        raise HTTPException(404, "MCP server not found")

    if refresh:
        if server.get("status") != "active":
            raise HTTPException(409, "MCP tool discovery requires an active approved server")
        if server.get("server_type") == "stdio" and user.role < Role.ADMIN:
            raise HTTPException(403, "Stdio MCP tool discovery requires admin or owner role")

    try:
        if refresh:
            tools = await discover_mcp_tools(server, pool)
            from_cache = False
        else:
            tools, from_cache = await get_tools_cached(server_id, org_id, pool)
    except MCPDiscoveryError as exc:
        cached = await repo.get_discovered_tools(server_id, org_id)
        discovered_at = cached.get("tools_discovered_at") if cached else None
        return {
            "tools": [],
            "from_cache": False,
            "discovered_at": discovered_at.isoformat() if discovered_at else None,
            "error": f"Connection failed: {exc}",
        }

    cached = await repo.get_discovered_tools(server_id, org_id)
    discovered_at = cached.get("tools_discovered_at") if cached else None
    return {
        "tools": tools,
        "from_cache": from_cache,
        "discovered_at": discovered_at.isoformat() if discovered_at else None,
        "error": None,
    }


# ── Hook Endpoints ───────────────────────────────────────────────────────


@router.get("/hooks")
async def list_hooks(
    user: AuthenticatedUser,
    status: Literal["proposed", "owner_approved", "active", "rejected"] | None = None,
    limit: int = 25,
    offset: int = 0,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    return await repo.list_hooks(
        str(user.organization_id),
        status=status,
        limit=min(limit, 200),
        offset=offset,
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )


@router.post("/hooks", status_code=201)
async def create_hook(body: CreateHook, user: AuthenticatedUser):
    _validate_user_definition_create(body.status, body.scope)
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    content = body.content or ""
    security_flags = scan_content_for_injection(content)
    if body.description:
        security_flags.extend(scan_content_for_injection(body.description))
    result = await repo.create_hook(
        name=body.name,
        description=body.description or "",
        trigger_event=body.trigger_event,
        action_type=body.action_type,
        content=content,
        config=body.config or {},
        org_id=str(user.organization_id),
        created_by=str(user.id),
        status=body.status,
        scope=body.scope,
        owner_user_id=str(user.id),
        proposal_reason=body.proposal_reason,
        proposal_evidence=body.proposal_evidence,
    )
    if security_flags:
        logger.warning("Hook definition '%s' flagged: %s", body.name, security_flags)
        result["security_warnings"] = security_flags
    return result


@router.get("/hooks/{hook_id}")
async def get_hook(hook_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    hook = await repo.get_hook(
        hook_id,
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not hook:
        raise HTTPException(404, "Hook not found")
    return hook


@router.patch("/hooks/{hook_id}")
async def update_hook(hook_id: str, body: UpdateHook, user: AuthenticatedUser):
    pool = await get_pool()
    if not await _can_manage(pool, user, "hook", hook_id):
        raise HTTPException(404, "Hook not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    updates = body.model_dump(exclude_none=True)
    try:
        result = await repo.update_hook(
            hook_id,
            str(user.organization_id),
            requester_role=user.role.value,
            **updates,
        )
    except BuiltInProtectionError as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not result:
        raise HTTPException(404, "Hook not found")
    return result


@router.post("/hooks/{hook_id}/approve")
async def approve_hook(hook_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "hook", hook_id)
    result = await repo.approve_hook(
        hook_id,
        str(user.organization_id),
        str(user.id),
        require_admin_approval=hook_admin_approval_required(
            organization_id=user.organization_id
        ),
    )
    if not result:
        raise HTTPException(404, "Hook not found or not in proposed status")
    return result


@router.post("/hooks/{hook_id}/reject")
async def reject_hook(
    hook_id: str, payload: RejectDefinitionRequest, user: AuthenticatedUser,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "hook", hook_id)
    result = await repo.reject_hook(
        hook_id, str(user.organization_id), str(user.id), reason=payload.reason,
    )
    if not result:
        raise HTTPException(404, "Hook not found or not in proposed status")
    return result


@router.delete("/hooks/{hook_id}", status_code=204)
async def delete_hook(hook_id: str, user: AuthenticatedUser):
    if not is_admin_role(user.role.value):
        raise HTTPException(403, "Forbidden: admin or owner role required")
    pool = await get_pool()
    if not await _can_manage(pool, user, "hook", hook_id):
        raise HTTPException(404, "Hook not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    if not await repo.delete_hook(hook_id, str(user.organization_id)):
        raise HTTPException(404, "Hook not found")


# ── Managed Tool Endpoints ───────────────────────────────────────────────


@router.get("/tools")
async def list_managed_tools(
    user: AuthenticatedUser,
    status: Literal["proposed", "owner_approved", "active", "rejected"] | None = None,
    limit: int = 25,
    offset: int = 0,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    result = await repo.list_managed_tools(
        str(user.organization_id),
        status=status,
        limit=min(limit, 200),
        offset=offset,
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    result["custom_tooling_enabled"] = custom_tooling_enabled(
        organization_id=user.organization_id
    )
    return result


@router.get("/tools/runtime-kinds")
async def list_tool_runtime_kinds(user: AuthenticatedUser):
    """Advertise which executor kinds this build can run.

    The UI needs this to offer only kinds that will actually work: a
    sandbox-less deployment must not present "Sandboxed Python" as a choice. The
    catalog is also what the create form uses to decide which fields to show.
    """
    from lucent.services.tool_runtimes import runtime_catalog

    sandboxes = custom_tooling_enabled(organization_id=user.organization_id)
    kinds = runtime_catalog()
    for kind in kinds:
        kind["available"] = sandboxes or not kind["requires_sandbox"]
    from lucent.services.builtin_tool_catalog import available_builtin_tools

    return {
        "runtime_kinds": kinds,
        "builtin_handlers": available_builtin_tools(),
        "sandboxes_enabled": sandboxes,
    }


@router.post("/tools", status_code=201)
async def create_managed_tool(body: CreateManagedTool, user: AuthenticatedUser):
    from lucent.services.tool_runtimes import runtime_requires_sandbox

    # The feature gate is per-kind: only sandbox-backed kinds need
    # `features.sandboxes_enabled`. A deployment that runs no containers can
    # still offer declarative HTTP and Lucent-native tools.
    if runtime_requires_sandbox(body.runtime_type) and not custom_tooling_enabled(
        organization_id=user.organization_id
    ):
        raise HTTPException(
            409,
            "Custom tooling is disabled for this organization because "
            "features.sandboxes_enabled is off",
        )
    _validate_user_definition_create(body.status, body.scope)
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    # Scan everything a model will read: the source code, the description, and the
    # declarative request templates (a URL or header value is as visible to the
    # model as a docstring).
    security_flags = scan_content_for_injection(body.source_code or "")
    if body.description:
        security_flags.extend(scan_content_for_injection(body.description))
    for value in _tool_config_strings(body.runtime_config):
        security_flags.extend(scan_content_for_injection(value))
    try:
        result = await repo.create_managed_tool(
            name=body.name,
            description=body.description or "",
            input_schema=body.input_schema,
            output_schema=body.output_schema,
            runtime_type=body.runtime_type,
            source_code=body.source_code,
            entrypoint=body.entrypoint,
            requirements=body.requirements,
            runtime_config=body.runtime_config,
            env_vars=body.env_vars,
            auth_policy=body.auth_policy,
            network_policy=body.network_policy,
            resource_limits=body.resource_limits,
            timeout_seconds=body.timeout_seconds,
            org_id=str(user.organization_id),
            created_by=str(user.id),
            status=body.status,
            scope=body.scope,
            owner_user_id=str(user.id),
            proposal_reason=body.proposal_reason,
            proposal_evidence=body.proposal_evidence,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if security_flags:
        logger.warning("Managed tool '%s' flagged: %s", body.name, security_flags)
        result["security_warnings"] = security_flags
    return result


@router.get("/tools/{tool_id}")
async def get_managed_tool(tool_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    tool = await repo.get_managed_tool(
        tool_id,
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not tool:
        raise HTTPException(404, "Managed tool not found")
    return tool


@router.patch("/tools/{tool_id}")
async def update_managed_tool(tool_id: str, body: UpdateManagedTool, user: AuthenticatedUser):
    pool = await get_pool()
    if not await _can_manage(pool, user, "managed_tool", tool_id):
        raise HTTPException(404, "Managed tool not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    updates = body.model_dump(exclude_none=True)
    try:
        result = await repo.update_managed_tool(
            tool_id,
            str(user.organization_id),
            requester_role=user.role.value,
            **updates,
        )
    except BuiltInProtectionError as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not result:
        raise HTTPException(404, "Managed tool not found")
    return result


@router.post("/tools/{tool_id}/approve")
async def approve_managed_tool(tool_id: str, user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "managed_tool", tool_id)
    result = await repo.approve_managed_tool(
        tool_id,
        str(user.organization_id),
        str(user.id),
        require_admin_approval=managed_tool_admin_approval_required(
            organization_id=user.organization_id
        ),
    )
    if not result:
        raise HTTPException(404, "Managed tool not found or not in proposed status")
    return result


@router.post("/tools/{tool_id}/reject")
async def reject_managed_tool(
    tool_id: str, payload: RejectDefinitionRequest, user: AuthenticatedUser,
):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    await _require_definition_approval_access(pool, user, "managed_tool", tool_id)
    result = await repo.reject_managed_tool(
        tool_id, str(user.organization_id), str(user.id), reason=payload.reason,
    )
    if not result:
        raise HTTPException(404, "Managed tool not found or not in proposed status")
    return result


@router.delete("/tools/{tool_id}", status_code=204)
async def delete_managed_tool(tool_id: str, user: AuthenticatedUser):
    if not is_admin_role(user.role.value):
        raise HTTPException(403, "Forbidden: admin or owner role required")
    pool = await get_pool()
    if not await _can_manage(pool, user, "managed_tool", tool_id):
        raise HTTPException(404, "Managed tool not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    if not await repo.delete_managed_tool(tool_id, str(user.organization_id)):
        raise HTTPException(404, "Managed tool not found")


@router.post("/tools/{tool_id}/run")
async def run_managed_tool_api(tool_id: str, body: RunManagedTool, user: AuthenticatedUser):
    pool = await get_pool()
    acl = AccessControlService(pool)
    if not await acl.can_access(str(user.id), "managed_tool", tool_id, str(user.organization_id)):
        raise HTTPException(404, "Managed tool not found")
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    tool = await repo.get_managed_tool(
        tool_id,
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )
    if not tool or tool.get("status") != "active":
        raise HTTPException(409, "Managed tool must be active before it can run")
    from lucent.services.managed_tools import (
        ManagedToolArgumentError,
        ManagedToolBlockedError,
        ManagedToolDefinitionError,
        ManagedToolExecutor,
    )

    executor = ManagedToolExecutor(repo)
    try:
        result = await executor.execute(
            tool=tool,
            arguments=body.arguments,
            org_id=str(user.organization_id),
            user_id=str(user.id),
            user_role=user.role.value,
            enforce_agent_grant=False,
        )
    except ManagedToolBlockedError as exc:
        raise HTTPException(403, str(exc))
    except ManagedToolArgumentError as exc:
        raise HTTPException(400, str(exc))
    except ManagedToolDefinitionError as exc:
        raise HTTPException(500, f"Managed tool definition is unusable: {exc}")
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return result.to_dict()


@router.post("/tools/{tool_id}/discover")
async def discover_managed_mcp_proxy_tools(tool_id: str, user: AuthenticatedUser):
    """Warm an active managed MCP proxy and cache its native tool descriptors."""
    pool = await get_pool()
    acl = AccessControlService(pool)
    org_id = str(user.organization_id)
    user_id = str(user.id)
    if not await acl.can_access(user_id, "managed_tool", tool_id, org_id):
        raise HTTPException(404, "Managed tool not found")

    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    tool = await repo.get_managed_tool(
        tool_id,
        org_id,
        requester_user_id=user_id,
        requester_role=user.role.value,
    )
    if not tool or tool.get("status") != "active":
        raise HTTPException(409, "Managed tool must be active before discovery")

    from lucent.services.managed_tools import (
        ManagedToolBlockedError,
        ManagedToolError,
        ManagedToolExecutor,
    )

    try:
        tools = await ManagedToolExecutor(repo).discover_mcp_proxy_tools(
            tool=tool,
            org_id=org_id,
            user_id=user_id,
            user_role=user.role.value,
            enforce_agent_grant=False,
        )
    except ManagedToolBlockedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ManagedToolError as exc:
        raise HTTPException(502, str(exc)) from exc

    updated = await repo.save_managed_mcp_proxy_tools(tool_id, tools, org_id)
    return {
        "tools": tools,
        "discovered_at": updated["tools_discovered_at"].isoformat() if updated else None,
    }


@router.post("/agents/{agent_id}/tools")
async def grant_managed_tool_to_agent(agent_id: str, body: GrantAccess, user: AuthenticatedUser):
    return await _attach_capability(
        agent_id=agent_id,
        capability_type="managed_tool",
        target_id=body.target_id,
        user=user,
    )


@router.delete("/agents/{agent_id}/tools/{tool_id}")
async def revoke_managed_tool_from_agent(agent_id: str, tool_id: str, user: AuthenticatedUser):
    return await _detach_capability(
        agent_id=agent_id,
        capability_type="managed_tool",
        target_id=tool_id,
        user=user,
    )


# ── Capability Consent ────────────────────────────────────────────────────
#
# Consent is per (user, agent, capability). It is how a person stays in control
# of what other people have attached to an agent they use — the mechanism that
# stops a hook or managed tool from being injected into their runs.


@router.get("/agents/{agent_id}/consents")
async def list_agent_consents(agent_id: str, user: AuthenticatedUser):
    """Return this user's consent state for every capability on the agent."""
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    org_id = str(user.organization_id)
    pending = await repo.list_pending_capability_consents(org_id, str(user.id))
    declined = await repo.list_declined_capability_consents(org_id, str(user.id))
    return {
        "pending": [item for item in pending if str(item["agent_id"]) == str(agent_id)],
        "declined": [item for item in declined if str(item["agent_id"]) == str(agent_id)],
    }


@router.get("/consents")
async def list_pending_consents(user: AuthenticatedUser):
    """Everything across all agents awaiting this user's approval or declined."""
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    org_id = str(user.organization_id)
    pending = await repo.list_pending_capability_consents(org_id, str(user.id))
    declined = await repo.list_declined_capability_consents(org_id, str(user.id))
    return {
        "pending": pending,
        "declined": declined,
        "total": len(pending) + len(declined),
    }


@router.post("/agents/{agent_id}/consents")
async def decide_agent_consent(agent_id: str, body: CapabilityConsentDecision, user: AuthenticatedUser):
    """Approve or decline one capability for this user."""
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    recorded = await repo.upsert_capability_consent(
        org_id=str(user.organization_id),
        agent_id=agent_id,
        user_id=str(user.id),
        capability_type=body.capability_type,
        capability_id=body.capability_id,
        state=body.decision,
    )
    if not recorded:
        raise HTTPException(404, "That capability is not attached to this agent")
    return {"status": body.decision}


# ── Pending Proposals ─────────────────────────────────────────────────────


@router.get("/proposals")
async def list_proposals(user: AuthenticatedUser):
    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))
    return await repo.get_pending_proposals(
        str(user.organization_id),
        requester_user_id=str(user.id),
        requester_role=user.role.value,
    )


# ── Import Endpoints ──────────────────────────────────────────────────────


@router.post("/import/preview")
async def preview_import(body: ImportRequest, user: AuthenticatedUser):
    """Preview an import — fetch, parse, and scan without creating anything.

    Returns the parsed definition, security findings, and what would be created.
    Use this to review before committing the import.
    """
    from lucent.services.definition_import import ImportSourceType, import_definition

    result = await import_definition(
        source_type=ImportSourceType(body.source_type),
        source=body.source,
        definition_type_hint=body.definition_type,
    )
    return result.to_dict()


@router.post("/import/commit", status_code=201)
async def commit_import(body: ImportRequest, user: AuthenticatedUser):
    """Import a definition — fetch, parse, scan, and create in proposed status.

    The definition goes through the normal approval workflow.
    Security findings are included in the response for admin review.
    """
    from lucent.services.definition_import import (
        DefinitionType,
        ImportSourceType,
        import_definition,
    )

    result = await import_definition(
        source_type=ImportSourceType(body.source_type),
        source=body.source,
        definition_type_hint=body.definition_type,
    )

    if not result.success:
        raise HTTPException(400, result.error or "Import failed")

    if result.has_critical_findings:
        # Don't create — return the findings for review
        return {
            "status": "blocked",
            "reason": "Critical security findings detected. Review findings before importing.",
            **result.to_dict(),
        }

    pool = await get_pool()
    repo = DefinitionRepository(pool, audit_repo=AuditRepository(pool))

    created = None
    if result.definition_type == DefinitionType.AGENT:
        created = await repo.create_agent(
            name=result.name,
            description=result.description,
            content=result.content,
            org_id=str(user.organization_id),
            created_by=str(user.id),
        )
        # If skill_names were specified, log them (can't auto-grant without existing skill IDs)
        if result.skill_names:
            created["suggested_skills"] = result.skill_names
    elif result.definition_type == DefinitionType.SKILL:
        created = await repo.create_skill(
            name=result.name,
            description=result.description,
            content=result.content,
            org_id=str(user.organization_id),
            created_by=str(user.id),
        )

    if not created:
        raise HTTPException(500, "Failed to create definition")

    return {
        "status": "imported",
        "definition": created,
        "security_findings": [
            {"severity": f.severity.value, "category": f.category, "detail": f.detail}
            for f in result.security_findings
        ],
        "source_url": result.source_url,
        "content_hash": result.content_hash,
    }
