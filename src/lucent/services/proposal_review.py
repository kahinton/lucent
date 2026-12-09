"""Reviewer decisions on proposals — one implementation, two surfaces.

A proposal is a definition row in one of five tables with a proposed/owner
approved status. Rejecting it is an ``UPDATE`` that flips the status and records
the reviewer's reason; the row and its content are never removed. The REST
endpoint and the MCP tool both call :func:`reject_proposal` here so their
validation, authorization, and write path cannot drift apart.

Authorization mirrors approval, not a broader privilege:

* an administrator/owner, or a principal with ``can_modify`` on the definition
  (its owner or a group admin), may reject — the same rule
  ``_require_definition_approval_access`` applies to approval;
* a hook or managed tool already in ``owner_approved`` still needs an
  administrator, matching the final-approval rule;
* MCP servers are administrator-only, matching the ``AdminUser`` approval
  dependency;
* a scoped agent context may create proposals but may not decide them
  (``_requires_unscoped_human``).

Built-in/protected content is not special-cased: protection guards editing a
definition's content (``_check_builtin_protection``), not the reviewer's right
to refuse the proposal, so rejecting a protected proposal works.
"""

from __future__ import annotations

from uuid import UUID

from lucent.access_control import AccessControlService
from lucent.db.definitions import DefinitionRepository
from lucent.rbac import Role


class ProposalRejectionError(Exception):
    """Base class for a rejection that did not write anything."""

    code = 400


class ProposalRejectionValidationError(ProposalRejectionError):
    """The request itself was invalid (empty reason, unknown kind)."""

    code = 422


class ProposalRejectionForbiddenError(ProposalRejectionError):
    """The caller lacks the privilege approval would require."""

    code = 403


class ProposalRejectionNotFoundError(ProposalRejectionError):
    """No rejectable proposal exists for this caller.

    Deliberately identical for a nonexistent id, another organization's id, and
    an id in a status that cannot be rejected, so the error never reveals
    whether a row exists.
    """

    code = 404


_NOT_FOUND = "Proposal not found"
_SCOPED_CONTEXT = (
    "Human approval required: scoped agent contexts may create proposals "
    "or follow-up requests, but cannot update active definitions, approve "
    "definitions, or grant skills/hooks/MCP servers."
)

# The five tables migration 179 added rejection provenance to. Sandbox
# templates are intentionally absent: they are not part of the proposal
# queue's rejection model, use a different status vocabulary
# (approved/rejected), and already carry reviewed_by/reviewed_at.
REJECTABLE_KINDS = frozenset({
    "agent",
    "skill",
    "hook",
    "managed_tool",
    "mcp_server",
})

_KIND_ALIASES = {
    "agent": "agent",
    "agents": "agent",
    "skill": "skill",
    "skills": "skill",
    "hook": "hook",
    "hooks": "hook",
    "tool": "managed_tool",
    "tools": "managed_tool",
    "managed-tool": "managed_tool",
    "managed_tools": "managed_tool",
    "managed_tool": "managed_tool",
    "mcp-server": "mcp_server",
    "mcp-servers": "mcp_server",
    "mcp_server": "mcp_server",
    "mcp_servers": "mcp_server",
}

_GETTERS = {
    "agent": "get_agent",
    "skill": "get_skill",
    "hook": "get_hook",
    "managed_tool": "get_managed_tool",
}


def normalize_kind(kind: str | None) -> str | None:
    """Return the canonical kind for a caller-supplied name, or ``None``."""
    if not kind:
        return None
    key = str(kind).strip().lower().replace(" ", "_")
    return _KIND_ALIASES.get(key) or _KIND_ALIASES.get(key.replace("_", "-"))


def _as_role(role: Role | str | None) -> Role:
    if isinstance(role, Role):
        return role
    return Role.from_string(role or "")


async def reject_proposal(
    *,
    pool,
    kind: str,
    proposal_id: str,
    reason: str | None,
    user_id: UUID | str,
    org_id: UUID | str,
    role: Role | str | None,
    memory_scope: str | None = None,
) -> dict:
    """Reject one proposal and return the preserved record.

    Raises a :class:`ProposalRejectionError` subclass — without writing — when
    the reason is blank, the kind is unknown, the caller lacks approval
    privilege, or no rejectable proposal is visible to them.
    """
    canonical = normalize_kind(kind)
    if canonical is None:
        raise ProposalRejectionValidationError(
            f"Unsupported proposal kind {kind!r}; expected one of: "
            + ", ".join(sorted(REJECTABLE_KINDS))
        )

    cleaned = (reason or "").strip()
    if not cleaned:
        raise ProposalRejectionValidationError(
            "A non-empty rejection reason is required to reject a proposal."
        )

    try:
        proposal_id = str(UUID(str(proposal_id)))
    except (AttributeError, TypeError, ValueError):
        # A malformed id is indistinguishable from an absent one.
        raise ProposalRejectionNotFoundError(_NOT_FOUND) from None

    if memory_scope is not None:
        raise ProposalRejectionForbiddenError(_SCOPED_CONTEXT)

    role_enum = _as_role(role)
    user_id = str(user_id)
    org_id = str(org_id)
    is_admin = role_enum >= Role.ADMIN

    repo = DefinitionRepository(pool)

    if canonical == "mcp_server":
        # Approval of an MCP server is administrator-only (AdminUser).
        if not is_admin:
            raise ProposalRejectionForbiddenError(
                "Administrative approval required"
            )
    else:
        if not is_admin:
            permitted = await AccessControlService(pool).can_modify(
                user_id, canonical, proposal_id, org_id,
            )
            if not permitted:
                raise ProposalRejectionNotFoundError(_NOT_FOUND)

        definition = await getattr(repo, _GETTERS[canonical])(
            proposal_id, org_id,
        )
        if definition is None:
            raise ProposalRejectionNotFoundError(_NOT_FOUND)

        # A hook/tool that one reviewer already owner-approved needs an
        # administrator to reject — the same rule approval enforces.
        if (
            canonical in {"hook", "managed_tool"}
            and definition.get("status") == "owner_approved"
            and role_enum < Role.ADMIN
        ):
            raise ProposalRejectionForbiddenError("Administrative approval required")

    record = await repo.reject_proposal(
        kind=canonical,
        record_id=proposal_id,
        org_id=org_id,
        rejected_by=user_id,
        reason=cleaned,
    )
    if record is None:
        raise ProposalRejectionNotFoundError(_NOT_FOUND)
    return record
