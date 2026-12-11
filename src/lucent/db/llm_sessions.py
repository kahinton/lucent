"""Repository for persisted LLM sessions, messages, and lineage events."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from asyncpg import Pool

from lucent.db.pool import scoped_acquire

logger = logging.getLogger(__name__)

# Advisory-lock namespace that serialises first-chat intro seeding for one
# user across replicas ("LCIT"). The lock is held for the whole check-and-
# insert transaction, so two tabs cannot both decide the user is new.
CHAT_INTRO_LOCK_NAMESPACE = 0x4C434954

# Explicit title for the session created to hold the first-chat greeting.
FIRST_CHAT_SESSION_TITLE = "Welcome"

_VALID_SESSION_KINDS = {
    "chat",
    "embedded_chat",
    "task",
    "request",
    "daemon",
    "schedule",
    "integration",
}
_VALID_SESSION_STATUSES = {"active", "idle", "archived", "deleted", "error"}
_VALID_MESSAGE_ROLES = {"system", "user", "assistant", "tool"}
_VALID_REQUEST_RELATIONS = {"created", "discussed", "reviewed", "handoff"}

# Event types that carry conversation content worth replaying to a model. Tool
# I/O is the point: without it a replayed turn reads as narration with no
# results. ``text_delta``/``usage`` are deliberately absent — they restate text
# the ``message`` rows already carry and would swamp the row count.
_REPLAY_EVENT_TYPES = (
    "message",
    "tool_call",
    "tool_result",
    "hook_context",
    "user_question",
    "user_question_result",
)
# Per-result cap for replayed tool output. Results are provider/tool payloads,
# and an unbounded one (a large search or file read) would consume the whole
# window; truncation is marked so the model knows the value was cut.
_REPLAY_TOOL_OUTPUT_MAX_CHARS = 4000
# Tool inputs are often whole file bodies. Past ~1k the replay value collapses:
# the model needs to know *which* call ran and on what, not its full payload.
_REPLAY_TOOL_INPUT_MAX_CHARS = 1000

# Upper bound on rows pulled before the budget walk, so one query never scans an
# unbounded transcript. Far above what a real budget admits (a 128k-token window
# holds well under 1000 rows at typical message sizes).
_REPLAY_ROW_FETCH_LIMIT = 2000
# Characters per token for prompt sizing. Matches ``llm.token_quota``'s
# conservative divisor so replay and quota refusal agree on what a prompt costs.
_CHARS_PER_TOKEN = 4
# Never spend the whole window on history: the current turn's message, the
# system prompt, tool schemas and the model's answer all need room. Leaves a
# quarter of the window unused by replay.
_REPLAY_WINDOW_HEADROOM = 0.75
# Used when the model's context window is unknown (0): a widely-served floor,
# enough for a real conversation without assuming a 1M-token budget.
_DEFAULT_REPLAY_CONTEXT_TOKENS = 32_000


def replay_char_budget(context_window: int | None) -> int:
    """Characters of history a model with this window can afford to replay.

    A fixed message count is arbitrary: 200 short messages underfill a large
    window, and 200 long ones overflow a small one. The window itself is the
    only honest limit.
    """
    tokens = int(context_window or 0) or _DEFAULT_REPLAY_CONTEXT_TOKENS
    return int(tokens * _REPLAY_WINDOW_HEADROOM) * _CHARS_PER_TOKEN


def _fit_char_budget(messages: list[dict], max_chars: int | None) -> list[dict]:
    """Keep the newest messages that fit ``max_chars``, in chronological order.

    ``messages`` arrives **oldest-first** (``list_messages`` always returns
    chronological order, whatever ``newest_first`` selected). The budget
    therefore walks from the tail, dropping old rows until the newest fit.

    Always keeps at least the newest row so one oversized message cannot yield
    an empty replay.
    """
    if not max_chars or max_chars <= 0:
        return messages
    kept: list[dict] = []
    used = 0
    for message in reversed(messages):
        size = len(str(message.get("content") or ""))
        if kept and used + size > max_chars:
            break
        kept.append(message)
        used += size
    return list(reversed(kept))


def _trim_to_user_turn(messages: list[dict]) -> list[dict]:
    """Drop leading (oldest) assistant rows so replay starts at a user turn.

    ``messages`` is oldest-first, so the window's oldest row is first. A window
    that begins mid-exchange opens the model's context on its own words with no
    question attached, which reads as "the conversation starts with me" and
    hides what those words answered. The newest rows are never touched.
    """
    trimmed = list(messages)
    while trimmed and trimmed[0].get("role") != "user":
        trimmed.pop(0)
    return trimmed if trimmed else messages
_SESSION_EXPERIENCE_TAGS = [
    "session-experience",
    "chat-session",
    "auto-captured",
]
_SIGNIFICANT_SESSION_TOOLS = {
    "create_request",
    "create_memory",
    "update_memory",
    "delete_memory",
    "link_request_memory",
    "link_task_memory",
    "record_task_output",
    "send_handoff",
    "create_task",
    "list_remotes",
    "propose_sandbox_template",
    "create_agent_definition",
    "update_agent_definition",
    "create_skill_definition",
    "update_skill_definition",
}
_TRIVIAL_USER_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(tell|crack|make).{0,20}\bjoke\b",
        r"\bjoke\b",
        r"\bthanks?\b",
        r"\bhello\b|\bhi\b|\bhey\b",
        r"\bwhat (have|did) we been working on\b",
        r"\bwhat('?s| is) going on\b",
        r"\bstatus update\b",
    )
]


def _uuid(value: str | UUID | None) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def title_from_message(content: str | None) -> str | None:
    """Derive a session title from the first line of a message."""

    if not content:
        return None
    first_line = " ".join(content.strip().splitlines()[0:1]).strip()
    if not first_line:
        return None
    return first_line[:80]


def _safe_metadata(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _message_preview(content: str | None, limit: int = 240) -> str:
    text = " ".join(str(content or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _is_trivial_user_text(text: str) -> bool:
    compact = " ".join((text or "").split())
    if len(compact) > 220:
        return False
    return any(pattern.search(compact) for pattern in _TRIVIAL_USER_PATTERNS)


def _session_capture_evaluation(
    *,
    session: dict,
    messages: list[dict],
    events: list[dict],
    requests: list[dict],
) -> dict[str, Any]:
    """Cheap deterministic signal check for session→experience capture."""
    user_messages = [m for m in messages if m.get("role") == "user"]
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    user_text = "\n".join(str(m.get("content") or "") for m in user_messages)
    assistant_text = "\n".join(str(m.get("content") or "") for m in assistant_messages)
    tool_names = [str(e.get("tool_name") or "") for e in events if e.get("tool_name")]
    significant_tools = sorted({t for t in tool_names if t in _SIGNIFICANT_SESSION_TOOLS})

    score = 0
    reasons: list[str] = []
    if requests:
        score += 4
        reasons.append("linked_requests")
    if significant_tools:
        score += 3
        reasons.append("mutating_tools")
    if len(user_messages) >= 2 and len(assistant_messages) >= 2:
        score += 1
        reasons.append("multi_turn")
    if len(user_text) >= 600 or len(assistant_text) >= 1200:
        score += 1
        reasons.append("substantial_transcript")
    if session.get("kind") in {"task", "request", "daemon", "integration"}:
        score += 2
        reasons.append("work_session_kind")

    trivial = (
        len(user_messages) <= 1
        and not requests
        and not significant_tools
        and _is_trivial_user_text(user_text)
    )
    should_capture = not trivial and (bool(requests) or bool(significant_tools) or score >= 3)
    return {
        "should_capture": should_capture,
        "score": score,
        "reasons": reasons,
        "trivial": trivial,
        "message_count": len(messages),
        "user_message_count": len(user_messages),
        "assistant_message_count": len(assistant_messages),
        "tool_names": sorted({t for t in tool_names if t}),
        "significant_tools": significant_tools,
        "request_ids": [str(r["request_id"]) for r in requests if r.get("request_id")],
    }


class LLMSessionRepository:
    """Persistence for provider-backed and provider-independent LLM sessions."""

    def __init__(self, pool: Pool):
        self.pool = pool

    async def find_embedded_interaction_session(
        self,
        *,
        org_id: str | UUID,
        user_id: str | UUID,
        interaction_id: str,
    ) -> dict[str, Any] | None:
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            row = await conn.fetchrow(
                """SELECT * FROM llm_sessions
                   WHERE organization_id = $1::uuid
                     AND user_id = $2::uuid
                     AND kind = 'embedded_chat'
                     AND status <> 'deleted'
                     AND metadata->>'interaction_id' = $3
                   ORDER BY COALESCE(last_message_at, updated_at, created_at) DESC
                   LIMIT 1""",
                str(org_id),
                str(user_id),
                interaction_id,
            )
        return dict(row) if row else None

    async def list_request_relations(
        self, request_id: str, organization_id: str | UUID
    ) -> list[dict[str, Any]]:
        """Links from this request to LLM sessions, org-scoped.

        The junction table carries no org/user columns of its own, so tenancy
        is enforced by joining ``llm_sessions.organization_id`` — a stale link
        to another org's session is dropped, not leaked. The org predicate
        also keeps this runnable from request handlers (bare ``scoped_acquire``
        has no tenant context there and would fail closed, silently hiding
        every linked session).
        """
        async with scoped_acquire(organization_id=str(organization_id)) as conn:
            rows = await conn.fetch(
                """SELECT r.session_id, r.relation
                   FROM llm_session_requests r
                   JOIN llm_sessions s ON s.id = r.session_id
                   WHERE r.request_id = $1 AND s.organization_id = $2::uuid
                   ORDER BY r.created_at DESC""",
                request_id,
                str(organization_id),
            )
        return [dict(row) for row in rows]

    async def user_owns_session(
        self,
        *,
        session_id: str,
        org_id: str,
        user_id: str,
    ) -> bool:
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            return bool(
                await conn.fetchval(
                    """SELECT EXISTS(
                           SELECT 1 FROM llm_sessions
                           WHERE id = $1::uuid AND organization_id = $2::uuid
                             AND user_id = $3::uuid
                       )""",
                    session_id,
                    org_id,
                    user_id,
                )
            )

    async def create_session(
        self,
        *,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        kind: str = "chat",
        title: str | None = None,
        summary: str | None = None,
        engine: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        agent_definition_id: str | UUID | None = None,
        provider_session_id: str | None = None,
        provider_metadata: dict[str, Any] | None = None,
        request_id: str | UUID | None = None,
        task_id: str | UUID | None = None,
        schedule_run_id: str | UUID | None = None,
        parent_session_id: str | UUID | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict:
        if kind not in _VALID_SESSION_KINDS:
            raise ValueError(f"Invalid LLM session kind: {kind}")
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            row = await conn.fetchrow(
                """INSERT INTO llm_sessions (
                       organization_id, user_id, kind, status, title, summary,
                       engine, model, reasoning_effort, agent_definition_id,
                       provider_session_id, provider_metadata, request_id,
                       task_id, schedule_run_id, parent_session_id, metadata,
                       last_message_at
                   ) VALUES (
                       $1, $2, $3, 'active', $4, $5, $6, $7, $8, $9,
                       $10, $11, $12, $13, $14, $15, $16, NULL
                   ) RETURNING *""",
                _uuid(org_id),
                _uuid(user_id),
                kind,
                title,
                summary,
                engine,
                model,
                reasoning_effort,
                _uuid(agent_definition_id),
                provider_session_id,
                provider_metadata or {},
                _uuid(request_id),
                _uuid(task_id),
                _uuid(schedule_run_id),
                _uuid(parent_session_id),
                metadata or {},
            )
        return dict(row)

    async def get_session(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        requester_role: str | None = None,
        include_archived: bool = False,
    ) -> dict | None:
        clauses = ["id = $1", "organization_id = $2"]
        params: list[Any] = [_uuid(session_id), _uuid(org_id)]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"user_id = ${len(params)}")
        if not include_archived:
            clauses.append("status <> 'deleted'")
        query = f"SELECT * FROM llm_sessions WHERE {' AND '.join(clauses)}"
        async with scoped_acquire(
            organization_id=org_id,
            user_id=user_id,
            role=requester_role,
        ) as conn:
            row = await conn.fetchrow(query, *params)
        return dict(row) if row else None

    async def list_sessions(
        self,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        kind: str | None = None,
        include_archived: bool = False,
        limit: int = 25,
        offset: int = 0,
    ) -> dict:
        params: list[Any] = [_uuid(org_id)]
        clauses = ["s.organization_id = $1"]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        if kind:
            if kind not in _VALID_SESSION_KINDS:
                raise ValueError(f"Invalid LLM session kind: {kind}")
            params.append(kind)
            clauses.append(f"s.kind = ${len(params)}")
        if not include_archived:
            clauses.append("s.status NOT IN ('archived', 'deleted')")
        where_sql = " AND ".join(clauses)
        count_query = f"SELECT COUNT(*) AS total FROM llm_sessions s WHERE {where_sql}"
        # project_name rides the list payload so session rows can badge their
        # project without a per-row lookup. JOIN is scoped by construction:
        # projects are (org, user)-owned and the session's org/user clauses
        # already bound the row, so a foreign project name cannot surface.
        query = (
            "SELECT s.*, p.name AS project_name, "
            "       COUNT(m.id) AS message_count, "
            "       COUNT(DISTINCT sr.request_id) AS linked_request_count "
            "FROM llm_sessions s "
            "LEFT JOIN projects p ON p.id = s.project_id "
            "    AND p.organization_id = s.organization_id AND p.user_id = s.user_id "
            "LEFT JOIN llm_messages m ON m.session_id = s.id "
            "LEFT JOIN llm_session_requests sr ON sr.session_id = s.id "
            f"WHERE {where_sql} "
            "GROUP BY s.id, p.id "
            "ORDER BY COALESCE(s.last_message_at, s.updated_at, s.created_at) DESC "
            f"LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
        )
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            total = await conn.fetchval(count_query, *params)
            rows = await conn.fetch(query, *params, limit, offset)
        return {
            "items": [dict(r) for r in rows],
            "total_count": int(total or 0),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(rows) < int(total or 0),
        }

    async def update_session(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        title: str | None = None,
        summary: str | None = None,
        engine: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        agent_definition_id: str | UUID | None = None,
        provider_session_id: str | None = None,
        provider_metadata: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        status: str | None = None,
    ) -> dict | None:
        if status is not None and status not in _VALID_SESSION_STATUSES:
            raise ValueError(f"Invalid LLM session status: {status}")
        sets: list[str] = []
        params: list[Any] = []

        def add(field: str, value: Any, cast: str = "") -> None:
            params.append(value)
            sets.append(f"{field} = ${len(params)}{cast}")

        if title is not None:
            add("title", title)
        if summary is not None:
            add("summary", summary)
        if engine is not None:
            add("engine", engine)
        if model is not None:
            add("model", model)
        if reasoning_effort is not None:
            add("reasoning_effort", reasoning_effort or None)
        if agent_definition_id is not None:
            add("agent_definition_id", _uuid(agent_definition_id))
        if provider_session_id is not None:
            add("provider_session_id", provider_session_id)
        if provider_metadata is not None:
            add("provider_metadata", provider_metadata)
        if metadata is not None:
            add("metadata", metadata)
        if status is not None:
            add("status", status)
            if status == "archived":
                sets.append("archived_at = COALESCE(archived_at, NOW())")
            elif status != "archived":
                sets.append("archived_at = NULL")

        if not sets:
            return await self.get_session(session_id, org_id, user_id=user_id)

        sets.append("updated_at = NOW()")
        params.append(_uuid(session_id))
        params.append(_uuid(org_id))
        clauses = [f"id = ${len(params) - 1}", f"organization_id = ${len(params)}"]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"user_id = ${len(params)}")
        query = (
            f"UPDATE llm_sessions SET {', '.join(sets)} "
            f"WHERE {' AND '.join(clauses)} RETURNING *"
        )
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            row = await conn.fetchrow(query, *params)
        return dict(row) if row else None

    async def mark_provider_initialized(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        provider_session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict | None:
        existing = await self.get_session(
            session_id,
            org_id,
            user_id=user_id,
            include_archived=True,
        )
        if not existing:
            return None
        merged = dict(existing.get("provider_metadata") or {})
        merged.update(metadata or {})
        merged["provider_initialized"] = True
        return await self.update_session(
            session_id,
            org_id,
            user_id=user_id,
            provider_session_id=provider_session_id or existing.get("provider_session_id"),
            provider_metadata=merged,
            status="idle",
        )

    async def add_message(
        self,
        session_id: str | UUID,
        *,
        role: str,
        content: str,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        turn_id: str | UUID | None = None,
        provider_message_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict:
        if role not in _VALID_MESSAGE_ROLES:
            raise ValueError(f"Invalid LLM message role: {role}")
        clauses = ["id = $1", "organization_id = $2"]
        params: list[Any] = [_uuid(session_id), _uuid(org_id)]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"user_id = ${len(params)}")
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                session = await conn.fetchrow(
                    f"""SELECT id, title, project_id FROM llm_sessions
                       WHERE {' AND '.join(clauses)}
                       FOR UPDATE""",
                    *params,
                )
                if not session:
                    raise ValueError("LLM session not found")
                sequence = await conn.fetchval(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM llm_messages WHERE session_id = $1",
                    _uuid(session_id),
                )
                row = await conn.fetchrow(
                    """INSERT INTO llm_messages
                           (session_id, turn_id, sequence, role, content,
                            provider_message_id, metadata, project_id)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                       RETURNING *""",
                    _uuid(session_id),
                    _uuid(turn_id),
                    sequence,
                    role,
                    content or "",
                    provider_message_id,
                    metadata or {},
                    session["project_id"],
                )
                title_update = ""
                title_params: list[Any] = []
                if role == "user" and not session.get("title"):
                    generated_title = title_from_message(content)
                    if generated_title:
                        title_update = ", title = $3"
                        title_params.append(generated_title)
                await conn.execute(
                    f"""UPDATE llm_sessions
                        SET last_message_at = NOW(), updated_at = NOW(), status = 'active'
                            {title_update}
                        WHERE id = $1 AND organization_id = $2""",
                    _uuid(session_id),
                    _uuid(org_id),
                    *title_params,
                )
        return dict(row)

    async def ensure_first_chat_intro(
        self,
        *,
        org_id: str | UUID,
        user_id: str | UUID,
        content: str,
        title: str = FIRST_CHAT_SESSION_TITLE,
        message_metadata: dict[str, Any] | None = None,
    ) -> tuple[str, bool]:
        """Create the caller's first chat session and seed the greeting once.

        Returns ``(session_id, seeded)``. ``seeded`` is true only for the call
        that wrote the greeting; every later call is a no-op that returns the
        session which already holds it (or the session that already holds the
        user's conversation).

        Exactly-once is enforced by a per-user advisory transaction lock held
        across the existence check and the insert, so two browser tabs or two
        replicas cannot both decide the user is new. The greeting is an
        ordinary ``assistant`` message with ``turn_id = NULL``: no ``llm_turns``
        row and no ``llm_session_events`` row are written, because a seeded
        greeting is not a model turn. It must never be resumed, replayed as a
        stream, or reconciled into ``interrupted``.

        The greeting is only written for a user with no prior chat
        conversation; existing users are never backfilled.
        """
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                # Serialise the whole decision + write per user. The lock is
                # released automatically when this transaction commits.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1, hashtext($2)::int)",
                    CHAT_INTRO_LOCK_NAMESPACE,
                    str(user_id),
                )

                existing_session = await conn.fetchval(
                    """SELECT id FROM llm_sessions
                       WHERE organization_id = $1::uuid AND user_id = $2::uuid
                         AND kind = 'chat'
                       ORDER BY created_at DESC
                       LIMIT 1""",
                    _uuid(org_id),
                    _uuid(user_id),
                )
                if existing_session:
                    return str(existing_session), False

                # A user who has already conversed anywhere in chat is not new,
                # even if their only session is the embedded widget's.
                prior_conversation = await conn.fetchval(
                    """SELECT s.id
                       FROM llm_messages m
                       JOIN llm_sessions s ON s.id = m.session_id
                       WHERE s.organization_id = $1::uuid
                         AND s.user_id = $2::uuid
                         AND s.kind IN ('chat', 'embedded_chat')
                         AND m.role IN ('user', 'assistant')
                       ORDER BY m.created_at DESC
                       LIMIT 1""",
                    _uuid(org_id),
                    _uuid(user_id),
                )
                if prior_conversation:
                    return str(prior_conversation), False

                session = await conn.fetchrow(
                    """INSERT INTO llm_sessions (
                           organization_id, user_id, kind, status, title,
                           metadata, last_message_at
                       ) VALUES ($1, $2, 'chat', 'active', $3, '{}'::jsonb, NOW())
                       RETURNING id, project_id""",
                    _uuid(org_id),
                    _uuid(user_id),
                    title,
                )
                await conn.execute(
                    """INSERT INTO llm_messages (
                           session_id, turn_id, sequence, role, content,
                           provider_message_id, metadata, project_id
                       ) VALUES ($1, NULL, 1, 'assistant', $2, NULL, $3, $4)""",
                    session["id"],
                    content,
                    message_metadata or {},
                    session["project_id"],
                )
                return str(session["id"]), True

    async def list_messages(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        requester_role: str | None = None,
        roles: set[str] | None = None,
        limit: int = 200,
        before_sequence: int | None = None,
        newest_first: bool = False,
    ) -> list[dict]:
        """Messages in chronological (oldest-first) order.

        ``limit`` alone selects the *oldest* N rows. Pass ``newest_first=True``
        to window from the end of the session instead — the newest N rows, still
        returned oldest-first. Model context must be built from the tail: an
        oldest-N window silently freezes a long conversation at its opening
        messages and drops everything since.
        """
        params: list[Any] = [_uuid(session_id), _uuid(org_id)]
        clauses = ["m.session_id = $1", "s.organization_id = $2"]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        if roles:
            invalid = roles - _VALID_MESSAGE_ROLES
            if invalid:
                raise ValueError(f"Invalid LLM message roles: {sorted(invalid)}")
            params.append(list(roles))
            clauses.append(f"m.role = ANY(${len(params)}::varchar[])")
        if before_sequence is not None:
            params.append(before_sequence)
            clauses.append(f"m.sequence < ${len(params)}")
        params.append(limit)
        order = "DESC" if newest_first else "ASC"
        query = (
            "SELECT m.* FROM llm_messages m "
            "JOIN llm_sessions s ON s.id = m.session_id "
            f"WHERE {' AND '.join(clauses)} "
            f"ORDER BY m.sequence {order} "
            f"LIMIT ${len(params)}"
        )
        async with scoped_acquire(
            organization_id=org_id,
            user_id=user_id,
            role=requester_role,
        ) as conn:
            rows = await conn.fetch(query, *params)
        messages = [dict(r) for r in rows]
        return list(reversed(messages)) if newest_first else messages

    async def replay_messages(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        requester_role: str | None = None,
        limit: int | None = None,
        max_chars: int | None = None,
        max_tool_output_chars: int = _REPLAY_TOOL_OUTPUT_MAX_CHARS,
    ) -> list[dict]:
        """The conversation as the model must see it: tail messages plus tool I/O.

        ``llm_messages`` holds only user and assistant prose. Tool calls and
        their results live in ``llm_session_events``, and nothing rebuilt them
        for a replayed turn — so a model resuming a long conversation saw its own
        narration ("let me check…") with no results in between, which is exactly
        the shape that invites fabricated IDs and numbers.

        Every turn in the window is reassembled from its events, in order, with
        each tool result inlined as an already-executed step:

            Tool call (already executed; result is final): list_remotes({...})
            Tool result: {...}

        Sizing. ``max_chars`` is the real budget: replay walks backwards from the
        newest message and stops when the budget is spent, so a long conversation
        fills the model's window instead of being cut at an arbitrary row count.
        ``limit`` is an optional hard row cap for callers that want one. Without
        it the only bound is the budget.

        The walk back stops at a user turn: replay must never begin mid-exchange
        with an assistant row, or the model opens on its own words with no
        question attached — which reads as "the conversation starts with me".
        Turns with no events (older than event capture) keep their persisted
        text, so no history is lost by replaying.
        """
        # No row cap unless the caller sets one; the budget decides. Asking for
        # a generous window keeps a single round-trip for ordinary sessions
        # while still bounding the query for very long ones.
        fetch_limit = limit if limit is not None else _REPLAY_ROW_FETCH_LIMIT
        messages = await self.list_messages(
            session_id,
            org_id,
            user_id=user_id,
            requester_role=requester_role,
            roles={"user", "assistant"},
            limit=fetch_limit,
            newest_first=True,
        )
        if limit is None:
            messages = _trim_to_user_turn(_fit_char_budget(messages, max_chars))
        turn_ids = [str(m["turn_id"]) for m in messages if m.get("turn_id")]
        if not turn_ids:
            return [
                {"role": m["role"], "content": str(m.get("content") or "")}
                for m in messages
            ]

        events_by_turn = await self.list_events_for_turns(
            turn_ids,
            org_id,
            user_id=user_id,
            requester_role=requester_role,
        )

        replay: list[dict] = []
        # A user row and its assistant reply share one ``turn_id``, so a turn's
        # events are expanded exactly once — when its final row is reached.
        # Expanding per row would replay every tool round twice; expanding only
        # on an assistant row would silently drop a turn whose reply was never
        # written (an interrupted turn), which is when tool context matters most.
        last_row_for_turn: dict[str, int] = {}
        for index, message in enumerate(messages):
            turn_id = str(message["turn_id"]) if message.get("turn_id") else ""
            if turn_id:
                last_row_for_turn[turn_id] = index

        for index, message in enumerate(messages):
            turn_id = str(message["turn_id"]) if message.get("turn_id") else ""
            rows = events_by_turn.get(turn_id) or []
            if not rows:
                # No event stream for this turn (pre-capture history): the
                # persisted row is the only record, so keep it verbatim.
                replay.append(
                    {"role": message["role"], "content": str(message.get("content") or "")}
                )
                continue
            if message["role"] != "assistant":
                # The user's own text is the persisted row. The assistant side
                # of the exchange (prose, tool calls, results) is appended after
                # it, once, when this turn's final row is reached.
                replay.append(
                    {"role": message["role"], "content": str(message.get("content") or "")}
                )
            if last_row_for_turn.get(turn_id) != index:
                continue
            replay.extend(
                _turn_events_to_history(
                    rows, max_tool_output_chars=max_tool_output_chars
                )
            )
        return replay

    async def list_events_for_turns(
        self,
        turn_ids: list[str],
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        requester_role: str | None = None,
        limit: int = 20000,
    ) -> dict[str, list[dict]]:
        """Event rows for a set of turns, grouped by turn id in turn order.

        Used to reassemble replayed model context. Only the event types that
        carry conversation content are fetched; token-usage and delta rows add
        nothing to a replay and dominate the row count.
        """
        if not turn_ids:
            return {}
        params: list[Any] = [
            [_uuid(turn) for turn in turn_ids],
            _uuid(org_id),
            list(_REPLAY_EVENT_TYPES),
        ]
        clauses = [
            "e.turn_id = ANY($1::uuid[])",
            "s.organization_id = $2",
            "e.event_type = ANY($3::varchar[])",
        ]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        params.append(limit)
        # Order by the turn's own event order. ``turn_seq`` is the replay
        # cursor for the turn; ``sequence`` is the durable total order and is
        # the fallback for rows written before the cursor column existed.
        # (No boolean/expression sort key: those collapse to a text sort and
        # silently scramble the interleaving of text and tool steps.)
        query = (
            "SELECT e.turn_id, COALESCE(e.turn_seq, e.sequence) AS replay_order, "
            "       e.event_type, e.tool_name, e.tool_input, e.tool_output, "
            "       e.detail, e.raw, e.created_at "
            "FROM llm_session_events e "
            "JOIN llm_sessions s ON s.id = e.session_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY e.turn_id, replay_order "
            f"LIMIT ${len(params)}"
        )
        async with scoped_acquire(
            organization_id=org_id,
            user_id=user_id,
            role=requester_role,
        ) as conn:
            rows = await conn.fetch(query, *params)
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(str(row["turn_id"]), []).append(dict(row))
        return grouped

    async def add_event(
        self,
        session_id: str | UUID,
        *,
        event_type: str,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        message_id: str | UUID | None = None,
        turn_id: str | UUID | None = None,
        turn_seq: int | None = None,
        sequence: int | None = None,
        tool_name: str | None = None,
        tool_input: Any = None,
        tool_output: Any = None,
        detail: str | None = None,
        raw: dict[str, Any] | None = None,
        visible: bool = True,
    ) -> dict:
        clauses = ["id = $1", "organization_id = $2"]
        params: list[Any] = [_uuid(session_id), _uuid(org_id)]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"user_id = ${len(params)}")
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                session_exists = await conn.fetchval(
                    f"""SELECT 1 FROM llm_sessions
                       WHERE {' AND '.join(clauses)}
                       FOR UPDATE""",
                    *params,
                )
                if not session_exists:
                    raise ValueError("LLM session not found")
                if sequence is None:
                    sequence = await conn.fetchval(
                        """SELECT COALESCE(MAX(sequence), 0) + 1
                           FROM llm_session_events WHERE session_id = $1""",
                        _uuid(session_id),
                    )
                # Append-only: events are never rewritten. If a caller passes
                # an explicit sequence that already exists (stale replay), the
                # existing row is authoritative and the insert is dropped.
                # Auto-sequenced inserts can never collide (MAX+1 is computed
                # under the session-row lock above), so this clause is a pure
                # defensive no-op against last-writer-wins overwrites.
                #
                # ``turn_seq`` is named only when a turn executor supplies it:
                # migration 171 adds the column, but the server must keep
                # persisting events on a database where that migration has not
                # been applied yet (rollout order is code, then migration,
                # then restart). A caller passing ``None`` gets the original
                # eleven-column statement unchanged.
                if turn_seq is None:
                    row = await conn.fetchrow(
                        """INSERT INTO llm_session_events
                               (session_id, message_id, turn_id, sequence, event_type,
                                tool_name, tool_input, tool_output, detail, raw, visible)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                           ON CONFLICT (session_id, sequence) DO NOTHING
                           RETURNING *""",
                        _uuid(session_id),
                        _uuid(message_id),
                        _uuid(turn_id),
                        sequence,
                        event_type[:64],
                        tool_name,
                        _json_value(tool_input),
                        _json_value(tool_output),
                        detail,
                        raw or {},
                        visible,
                    )
                else:
                    row = await conn.fetchrow(
                        """INSERT INTO llm_session_events
                               (session_id, message_id, turn_id, sequence, event_type,
                                tool_name, tool_input, tool_output, detail, raw, visible,
                                turn_seq)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                           ON CONFLICT (session_id, sequence) DO NOTHING
                           RETURNING *""",
                        _uuid(session_id),
                        _uuid(message_id),
                        _uuid(turn_id),
                        sequence,
                        event_type[:64],
                        tool_name,
                        _json_value(tool_input),
                        _json_value(tool_output),
                        detail,
                        raw or {},
                        visible,
                        int(turn_seq),
                    )
                if row is None:
                    logger.warning(
                        "add_event dropped duplicate (session_id, sequence): "
                        "session=%s sequence=%s type=%s (append-only guard)",
                        session_id,
                        sequence,
                        event_type,
                    )
                    return {"id": None, "dropped_duplicate": True}
                await conn.execute(
                    "UPDATE llm_sessions SET updated_at = NOW() WHERE id = $1",
                    _uuid(session_id),
                )
        return dict(row)

    async def list_events(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        requester_role: str | None = None,
        limit: int = 500,
        visible_only: bool = False,
        newest_first: bool = False,
    ) -> list[dict]:
        params: list[Any] = [_uuid(session_id), _uuid(org_id)]
        clauses = ["e.session_id = $1", "s.organization_id = $2"]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        if visible_only:
            clauses.append("e.visible = TRUE")
        params.append(limit)
        # DESC+limit selects the newest N rows (bounded slice of a long
        # session); ASC is the legacy full-tail order for other callers.
        order = "DESC" if newest_first else "ASC"
        query = (
            "SELECT e.* FROM llm_session_events e "
            "JOIN llm_sessions s ON s.id = e.session_id "
            f"WHERE {' AND '.join(clauses)} "
            f"ORDER BY e.sequence {order} "
            f"LIMIT ${len(params)}"
        )
        async with scoped_acquire(
            organization_id=org_id,
            user_id=user_id,
            role=requester_role,
        ) as conn:
            rows = await conn.fetch(query, *params)
        return [dict(r) for r in rows]

    async def list_turn_events(
        self,
        turn_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        after_turn_seq: int = 0,
        limit: int = 5000,
    ) -> list[dict]:
        """Ordered replay cursor for one turn (migration 171's ``turn_seq``).

        Ownership is inherited from the session through the join, exactly like
        ``list_events``; rows written before the turn_seq column existed are
        excluded because their cursor is NULL and they belong to no turn.
        """
        params: list[Any] = [_uuid(turn_id), _uuid(org_id), int(after_turn_seq)]
        clauses = [
            "e.turn_id = $1",
            "s.organization_id = $2",
            "e.turn_seq > $3",
            "e.turn_seq IS NOT NULL",
        ]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        params.append(limit)
        query = (
            "SELECT e.* FROM llm_session_events e "
            "JOIN llm_sessions s ON s.id = e.session_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY e.turn_seq ASC "
            f"LIMIT ${len(params)}"
        )
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            rows = await conn.fetch(query, *params)
        return [dict(r) for r in rows]

    async def turn_has_rendered_text(
        self,
        turn_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
    ) -> bool:
        """Whether this turn ever persisted assistant-visible text.

        Used by replay to decide whether a completed turn's reply is already
        represented by ``message``/``text_delta`` events, so the persisted
        assistant row is not replayed a second time. Deliberately independent
        of the client cursor: a resumed stream still must not duplicate text
        the client saw in an earlier connection.
        """
        params: list[Any] = [_uuid(turn_id), _uuid(org_id)]
        clauses = [
            "e.turn_id = $1",
            "s.organization_id = $2",
            "e.event_type IN ('message', 'text_delta')",
        ]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        query = (
            "SELECT EXISTS(SELECT 1 FROM llm_session_events e "
            "JOIN llm_sessions s ON s.id = e.session_id "
            f"WHERE {' AND '.join(clauses)})"
        )
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            return bool(await conn.fetchval(query, *params))

    async def get_turn_assistant_message(
        self,
        turn_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
    ) -> dict | None:
        """The assistant reply persisted for a turn, if there is one.

        A completed turn's final answer lives in ``llm_messages``; when the
        engine returned a result without streaming a ``message`` event there is
        no event row to replay, so a viewer attaching after completion reads it
        here to render the reply rather than an empty assistant row.
        """
        params: list[Any] = [_uuid(turn_id), _uuid(org_id)]
        clauses = [
            "m.turn_id = $1",
            "s.organization_id = $2",
            "m.role = 'assistant'",
        ]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        query = (
            "SELECT m.* FROM llm_messages m "
            "JOIN llm_sessions s ON s.id = m.session_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY m.sequence ASC LIMIT 1"
        )
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            row = await conn.fetchrow(query, *params)
        return dict(row) if row else None

    async def upsert_report_card(
        self,
        session_id: str | UUID,
        *,
        request_id: str | UUID,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        detail: str | None = None,
        raw: dict[str, Any] | None = None,
        turn_id: str | UUID | None = None,
        message_id: str | UUID | None = None,
    ) -> tuple[dict | None, bool]:
        """Create or refresh the single report card for one request.

        Deliberately the ONE mutable event type. ``llm_session_events`` is an
        append-only log for tool calls, messages and reasoning, because those are
        historical facts. A report card is not a historical fact — it is a
        *projection* of where one request currently stands. Appending a second
        card per status change left the transcript showing "ready for review"
        forever whenever the request later completed, and every reader had to
        reconcile several cards to learn one current state.

        Returns ``(row, created)``. ``created`` is False when the card already
        carried this exact ``dedupe_key`` (a replay), in which case nothing is
        written and the caller should treat it as a no-op.
        """
        key = (raw or {}).get("dedupe_key")
        async with scoped_acquire(
            organization_id=org_id,
            user_id=user_id,
        ) as conn:
            async with conn.transaction():
                existing = await conn.fetchrow(
                    """SELECT * FROM llm_session_events
                       WHERE session_id = $1
                         AND event_type = 'subagent_report'
                         AND raw->>'request_id' = $2
                       ORDER BY sequence DESC
                       LIMIT 1
                       FOR UPDATE""",
                    _uuid(session_id),
                    str(request_id),
                )
                if existing is not None:
                    existing_raw = (
                        existing["raw"] if isinstance(existing["raw"], dict) else {}
                    )
                    if key and existing_raw.get("dedupe_key") == key:
                        return dict(existing), False
                    updated = await conn.fetchrow(
                        """UPDATE llm_session_events
                           SET detail = $2,
                               raw = $3,
                               message_id = COALESCE($4, message_id),
                               turn_id = COALESCE($5, turn_id),
                               visible = TRUE
                           WHERE id = $1
                           RETURNING *""",
                        existing["id"],
                        detail,
                        raw or {},
                        _uuid(message_id),
                        _uuid(turn_id),
                    )
                    await conn.execute(
                        "UPDATE llm_sessions SET updated_at = NOW() WHERE id = $1",
                        _uuid(session_id),
                    )
                    return dict(updated), True

                sequence = await conn.fetchval(
                    """SELECT COALESCE(MAX(sequence), 0) + 1
                       FROM llm_session_events WHERE session_id = $1""",
                    _uuid(session_id),
                )
                row = await conn.fetchrow(
                    """INSERT INTO llm_session_events
                           (session_id, message_id, turn_id, sequence, event_type,
                            detail, raw, visible)
                       VALUES ($1, $2, $3, $4, 'subagent_report', $5, $6, TRUE)
                       ON CONFLICT (session_id, sequence) DO NOTHING
                       RETURNING *""",
                    _uuid(session_id),
                    _uuid(message_id),
                    _uuid(turn_id),
                    sequence,
                    detail,
                    raw or {},
                )
                if row is None:
                    return None, False
                await conn.execute(
                    "UPDATE llm_sessions SET updated_at = NOW() WHERE id = $1",
                    _uuid(session_id),
                )
                return dict(row), True

    async def link_request(
        self,
        session_id: str | UUID,
        request_id: str | UUID,
        *,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        message_id: str | UUID | None = None,
        event_id: str | UUID | None = None,
        relation: str = "created",
        set_origin_if_empty: bool = True,
    ) -> dict | None:
        if relation not in _VALID_REQUEST_RELATIONS:
            raise ValueError(f"Invalid LLM session request relation: {relation}")
        clauses = ["s.id = $1", "s.organization_id = $2"]
        params: list[Any] = [_uuid(session_id), _uuid(org_id)]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"s.user_id = ${len(params)}")
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                session_exists = await conn.fetchval(
                    f"SELECT 1 FROM llm_sessions s WHERE {' AND '.join(clauses)}",
                    *params,
                )
                request_exists = await conn.fetchval(
                    "SELECT 1 FROM requests WHERE id = $1 AND organization_id = $2",
                    _uuid(request_id),
                    _uuid(org_id),
                )
                if not session_exists or not request_exists:
                    return None
                row = await conn.fetchrow(
                    """INSERT INTO llm_session_requests
                           (session_id, request_id, message_id, event_id, relation)
                       VALUES ($1, $2, $3, $4, $5)
                       ON CONFLICT (session_id, request_id, relation) DO UPDATE
                       SET message_id = COALESCE(
                               llm_session_requests.message_id,
                               EXCLUDED.message_id
                           ),
                           event_id = COALESCE(llm_session_requests.event_id, EXCLUDED.event_id)
                       RETURNING *""",
                    _uuid(session_id),
                    _uuid(request_id),
                    _uuid(message_id),
                    _uuid(event_id),
                    relation,
                )
                if set_origin_if_empty:
                    await conn.execute(
                        """UPDATE requests
                           SET origin_session_id = COALESCE(origin_session_id, $1),
                               origin_message_id = COALESCE(origin_message_id, $2),
                               origin_event_id = COALESCE(origin_event_id, $3),
                               updated_at = NOW()
                           WHERE id = $4 AND organization_id = $5""",
                        _uuid(session_id),
                        _uuid(message_id),
                        _uuid(event_id),
                        _uuid(request_id),
                        _uuid(org_id),
                    )
        return dict(row) if row else None

    async def has_messages_with_kind(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        kind: str,
        after_sequence: int | None = None,
    ) -> bool:
        """Whether an assistant message of this ``metadata.kind`` exists.

        Used by chat to detect transcript rows the provider has never seen.
        Background report replies are written straight to the transcript, so a
        resumed provider session would be missing them; the caller must fall
        back to replaying history instead of resuming.
        """
        params: list[Any] = [_uuid(session_id), _uuid(org_id), kind]
        clause = ""
        if after_sequence is not None:
            params.append(after_sequence)
            clause = f" AND m.sequence > ${len(params)}"
        async with scoped_acquire(organization_id=org_id) as conn:
            row = await conn.fetchval(
                """SELECT 1
                   FROM llm_messages m
                   JOIN llm_sessions s ON s.id = m.session_id
                   WHERE m.session_id = $1 AND s.organization_id = $2::uuid
                     AND m.role = 'assistant'
                     AND m.metadata->>'kind' = $3"""
                + clause
                + " LIMIT 1",
                *params,
            )
        return bool(row)

    async def get_session_detail(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        requester_role: str | None = None,
        include_events: bool = True,
    ) -> dict | None:
        session = await self.get_session(
            session_id,
            org_id,
            user_id=user_id,
            requester_role=requester_role,
            include_archived=True,
        )
        if not session:
            return None
        session["messages"] = await self.list_messages(
            session_id,
            org_id,
            user_id=user_id,
            requester_role=requester_role,
            limit=500,
        )
        # Replay window: visible events only, newest-first, sized to the
        # 500-message turn window. Live rendering rides the full SSE stream,
        # so reload must return the events for the same recent turns — an
        # oldest-N slice over ALL rows (mostly invisible text_delta/usage)
        # silently dropped every recent tool/hook event from long sessions.
        # Rows stay append-only; this only changes which rows are served.
        events = await self.list_events(
            session_id,
            org_id,
            user_id=user_id,
            requester_role=requester_role,
            limit=2000,
            visible_only=True,
            newest_first=True,
        )
        session["events"] = list(reversed(events)) if include_events else []
        async with scoped_acquire(
            organization_id=org_id,
            user_id=user_id,
            role=requester_role,
        ) as conn:
            rows = await conn.fetch(
                """SELECT lsr.*, r.title AS request_title, r.status AS request_status
                   FROM llm_session_requests lsr
                   JOIN requests r ON r.id = lsr.request_id
                   WHERE lsr.session_id = $1 AND r.organization_id = $2
                   ORDER BY lsr.created_at DESC""",
                _uuid(session_id),
                _uuid(org_id),
            )
        session["requests"] = [dict(r) for r in rows]
        return session

    async def evaluate_experience_capture(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
    ) -> dict[str, Any]:
        """Return session detail plus deterministic capture eligibility signals."""
        session = await self.get_session_detail(
            session_id,
            org_id,
            user_id=user_id,
            include_events=True,
        )
        if not session:
            return {
                "session": None,
                "evaluation": {"should_capture": False, "reason": "session_not_found"},
            }
        evaluation = _session_capture_evaluation(
            session=session,
            messages=session.get("messages") or [],
            events=session.get("events") or [],
            requests=session.get("requests") or [],
        )
        return {"session": session, "evaluation": evaluation}

    async def maybe_capture_experience(
        self,
        session_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        content_override: str | None = None,
        summary_mode: str = "deterministic",
        summary_model: str | None = None,
        summary_error: str | None = None,
    ) -> dict[str, Any]:
        """Create or update one experience memory summarizing a meaningful session.

        This intentionally avoids an LLM call. Capture is based on durable signals
        already stored for the session: linked requests, mutating tool events,
        transcript size, and session kind. Trivial chats are skipped.
        """
        capture_context = await self.evaluate_experience_capture(
            session_id,
            org_id,
            user_id=user_id,
        )
        session = capture_context.get("session")
        if not session:
            return {"status": "skipped", "reason": "session_not_found"}

        metadata = _safe_metadata(session.get("metadata"))
        if metadata.get("experience_capture_disabled"):
            return {"status": "skipped", "reason": "capture_disabled"}

        evaluation = capture_context["evaluation"]
        if not evaluation["should_capture"]:
            merged = {
                **metadata,
                "experience_capture": {
                    "status": "skipped",
                    "reason": "insufficient_signal",
                    "evaluated_at": datetime.now(timezone.utc).isoformat(),
                    "score": evaluation["score"],
                    "trivial": evaluation["trivial"],
                },
            }
            await self.update_session(session_id, org_id, user_id=user_id, metadata=merged)
            return {
                "status": "skipped",
                "reason": "insufficient_signal",
                "evaluation": evaluation,
            }

        from lucent.db.memory import MemoryRepository

        memory_repo = MemoryRepository(self.pool)
        existing_memory_id = metadata.get("experience_memory_id")
        existing_memory = None
        if existing_memory_id:
            try:
                existing_memory = await memory_repo.get(
                    UUID(str(existing_memory_id)),
                    organization_id=org_id,
                    user_id=user_id,
                )
            except ValueError:
                existing_memory = None

        if not existing_memory:
            async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
                row = await conn.fetchrow(
                    """SELECT id
                       FROM memories
                       WHERE organization_id = $1
                         AND type = 'experience'
                         AND deleted_at IS NULL
                         AND metadata->>'session_id' = $2
                       ORDER BY updated_at DESC
                       LIMIT 1""",
                    _uuid(org_id),
                    str(session_id),
                )
            if row:
                existing_memory = await memory_repo.get(
                    row["id"],
                    organization_id=org_id,
                    user_id=user_id,
                )

        normalized_override = (content_override or "").strip()
        if normalized_override == "NO_EXPERIENCE_NEEDED":
            normalized_override = ""
        content = normalized_override or self._build_session_experience_content(
            session,
            evaluation,
        )
        memory_metadata = {
            "source": "llm_session",
            "session_id": str(session["id"]),
            "session_kind": session.get("kind"),
            "session_title": session.get("title"),
            "request_ids": evaluation["request_ids"],
            "tool_names": evaluation["tool_names"],
            "significant_tools": evaluation["significant_tools"],
            "message_count": evaluation["message_count"],
            "capture_score": evaluation["score"],
            "capture_reasons": evaluation["reasons"],
            "summary_mode": summary_mode,
            "summary_model": summary_model,
            "summary_error": summary_error,
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        importance = min(8, max(4, 3 + int(evaluation["score"])))

        if existing_memory:
            existing_tags = list(existing_memory.get("tags") or [])
            tags = list(dict.fromkeys(existing_tags + _SESSION_EXPERIENCE_TAGS))
            existing_meta = _safe_metadata(existing_memory.get("metadata"))
            memory = await memory_repo.update(
                existing_memory["id"],
                content=content,
                tags=tags,
                importance=importance,
                metadata={**existing_meta, **memory_metadata},
                organization_id=org_id,
                user_id=user_id,
            )
            status = "updated"
        else:
            # Attribution is resolved from the owning user record by
            # MemoryRepository.create; the session title is user-authored
            # text and must never reach memories.username.
            memory = await memory_repo.create(
                username=None,
                type="experience",
                content=content,
                tags=list(_SESSION_EXPERIENCE_TAGS),
                importance=importance,
                metadata=memory_metadata,
                user_id=session.get("user_id"),
                organization_id=session.get("organization_id"),
            )
            status = "created"

        if not memory:
            return {"status": "skipped", "reason": "memory_write_failed"}

        try:
            await self._link_session_experience_to_requests(
                memory_id=memory["id"],
                org_id=org_id,
                user_id=user_id,
                request_ids=evaluation["request_ids"],
            )
        except Exception:
            logger.exception("Failed to link session experience memory to requests")

        merged = {
            **metadata,
            "experience_memory_id": str(memory["id"]),
            "experience_capture": {
                "status": status,
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "score": evaluation["score"],
                "reasons": evaluation["reasons"],
            },
        }
        await self.update_session(session_id, org_id, user_id=user_id, metadata=merged)
        try:
            await self.add_event(
                session_id,
                org_id=org_id,
                user_id=user_id,
                event_type="experience_memory_captured",
                detail=f"Session experience memory {status}: {memory['id']}",
                raw={"memory_id": str(memory["id"]), "status": status},
                visible=False,
            )
        except Exception:
            pass

        return {
            "status": status,
            "memory_id": str(memory["id"]),
            "evaluation": evaluation,
        }

    def _build_session_experience_content(
        self,
        session: dict,
        evaluation: dict[str, Any],
    ) -> str:
        messages = session.get("messages") or []
        requests = session.get("requests") or []
        user_messages = [m for m in messages if m.get("role") == "user"]
        assistant_messages = [m for m in messages if m.get("role") == "assistant"]
        first_user = _message_preview(user_messages[0].get("content") if user_messages else "")
        latest_user = _message_preview(user_messages[-1].get("content") if user_messages else "")
        latest_assistant = _message_preview(
            assistant_messages[-1].get("content") if assistant_messages else ""
        )
        request_lines = [
            f"- {r.get('request_title') or r.get('request_id')} "
            f"({r.get('request_status', 'unknown')}, relation={r.get('relation')})"
            for r in requests[:10]
        ]
        tool_names = evaluation.get("tool_names") or []
        title = session.get("title") or first_user or "Untitled session"
        captured_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        parts = [
            f"# Session experience: {title}",
            "",
            f"Captured: {captured_at}",
            f"Session ID: {session.get('id')}",
            f"Kind: {session.get('kind', 'chat')}",
            f"Signal: score={evaluation.get('score')} "
            f"reasons={', '.join(evaluation.get('reasons') or []) or 'n/a'}",
            "",
            "## Conversation focus",
            f"- First user ask: {first_user or 'n/a'}",
            f"- Latest user ask: {latest_user or 'n/a'}",
            f"- Latest assistant outcome: {latest_assistant or 'n/a'}",
            "",
            "## Linked work",
        ]
        parts.extend(request_lines or ["- No linked requests."])
        parts.extend([
            "",
            "## Tool/work signals",
            f"- Tools observed: {', '.join(tool_names) if tool_names else 'none'}",
            f"- Messages: {evaluation.get('message_count', 0)} "
            f"({evaluation.get('user_message_count', 0)} user, "
            f"{evaluation.get('assistant_message_count', 0)} assistant)",
            "",
            "## Why this was captured",
            "This session crossed Lucent's deterministic significance threshold "
            "for durable experience capture. It is intended as glue linking "
            "conversation context, requests, task outputs, and later learning extraction.",
        ])
        return "\n".join(parts)

    async def _link_session_experience_to_requests(
        self,
        *,
        memory_id: str | UUID,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        request_ids: list[str],
    ) -> None:
        if not request_ids:
            return
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            for request_id in request_ids:
                try:
                    await conn.execute(
                        """INSERT INTO request_memories (request_id, memory_id, relation)
                           SELECT $1::uuid, $2::uuid, 'context'
                           WHERE EXISTS (
                               SELECT 1 FROM requests
                               WHERE id = $1::uuid AND organization_id = $3::uuid
                           )
                           ON CONFLICT DO NOTHING""",
                        request_id,
                        str(memory_id),
                        str(org_id),
                    )
                except Exception:
                    continue


def _json_value(value: Any) -> Any:
    """Normalize arbitrary values into JSONB-compatible shapes."""
    if value is None or isinstance(value, (dict, list, str, int, float, bool)):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return str(value)


def _event_text(row: dict[str, Any]) -> str:
    """Text content of a ``message`` event.

    ``raw.content`` is what the engine emitted; ``detail`` is the persisted
    fallback for rows written by an older path.
    """
    raw = row.get("raw") or {}
    if isinstance(raw, dict) and raw.get("content"):
        return str(raw["content"])
    return str(row.get("detail") or "")


def _event_json_text(value: Any) -> str:
    """Render a tool input/output value as text, unwrapping JSONB strings.

    ``tool_output`` is stored as a JSONB *string* holding the tool's payload, so
    ``#>> '{}'`` semantics are needed: returning the quoted form would hand the
    model escaped JSON instead of the result.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:  # pragma: no cover - defensive
        return str(value)


def _turn_events_to_history(
    rows: list[dict[str, Any]],
    *,
    max_tool_output_chars: int,
    max_tool_input_chars: int = _REPLAY_TOOL_INPUT_MAX_CHARS,
) -> list[dict[str, str]]:
    """Reassemble one turn's events into the assistant turns a model replays.

    Text that preceded a tool call stays with that call, so the model sees the
    causality it actually produced: "let me check X" immediately followed by X's
    result, rather than narration with a silent gap.

    Tool results are framed as already executed and final. A replayed result
    must never read like a fresh instruction, and a model must not conclude it
    should run the call again.
    """
    history: list[dict[str, str]] = []
    pending_text: list[str] = []

    def flush_text() -> None:
        text = "".join(pending_text).strip()
        pending_text.clear()
        if text:
            history.append({"role": "assistant", "content": text})

    for row in rows:
        event_type = str(row.get("event_type") or "")
        if event_type == "message":
            # ``message`` is the durable complete form of the prose that
            # preceded it. Replaying both would duplicate every reply, so the
            # durable message *replaces* whatever prose is pending. This is the
            # only place a reply is emitted; dropping it instead would replay
            # tool traffic with none of the conversation it belongs to.
            pending_text.clear()
            text = _event_text(row).strip()
            if text:
                history.append({"role": "assistant", "content": text})
        elif event_type == "tool_call":
            tool = str(row.get("tool_name") or "unknown")
            args = _event_json_text(row.get("tool_input")) or "{}"
            # Tool *inputs* can be enormous (a whole file passed to an edit
            # tool). The call's identity is what the model needs when replaying;
            # the full payload re-consumes the window every turn.
            if len(args) > max_tool_input_chars:
                args = (
                    args[:max_tool_input_chars]
                    + f"… [truncated at {max_tool_input_chars} characters]"
                )
            flush_text()
            history.append(
                {
                    "role": "assistant",
                    "content": f"Tool call (already executed; result is final): {tool}({args})",
                }
            )
        elif event_type == "tool_result":
            tool = str(row.get("tool_name") or "unknown")
            output = _event_json_text(row.get("tool_output"))
            if len(output) > max_tool_output_chars:
                output = (
                    output[:max_tool_output_chars]
                    + f"\n… [truncated at {max_tool_output_chars} characters]"
                )
            history.append({"role": "assistant", "content": f"Tool result ({tool}): {output}"})
    # Prose produced before a turn ended without a durable message (an
    # interrupted step) is still real context.
    flush_text()
    return history
