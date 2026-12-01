"""Repository for proactive Lucent↔user interactions.

A user interaction is a durable conversational handoff from the daemon,
workflow engine, or another Lucent subsystem to a human.  It can carry
structured references to the exact requests, memories, task outputs, workflow
runs, or chat sessions that motivated the message so future daemon cycles can
resume from the saved context instead of rediscovering it.

Handoffs are strictly per-user private, enforced by DB CHECK
(ck_user_interactions_user_not_null, migration 113): every row carries a
concrete owner ``user_id``.  There is no org-addressable/broadcast class —
``create_interaction`` refuses ``user_id=None`` and every read clause filters
on an exact owner match.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from asyncpg import Pool
from lucent.db.pool import scoped_acquire

VALID_INTERACTION_SOURCES = {
    "daemon",
    "workflow",
    "task",
    "request",
    "integration",
    "system",
    "human",
}
VALID_INTERACTION_TYPES = {
    "message",
    "clarification",
    "review",
    "decision",
    "workflow_output",
    "handoff",
}
VALID_INTERACTION_STATUSES = {
    "open",
    "waiting_on_user",
    "responded",
    "resolved",
    "dismissed",
}
OPEN_INTERACTION_STATUSES = {"open", "waiting_on_user", "responded"}

# Statuses a bulk "close" may target. Deliberately a strict subset of
# VALID_INTERACTION_STATUSES: closing a handoff only moves it out of the active
# set, so reopening-style targets (open/responded/...) are refused rather than
# silently written.
CLOSE_INTERACTION_STATUSES = {"resolved", "dismissed"}
# Upper bound for one bulk-close request. Large enough for a full page of
# handoffs, small enough that a crafted request cannot pin a connection.
MAX_BULK_CLOSE_INTERACTIONS = 100
VALID_REFERENCE_TYPES = {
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
VALID_SENDER_TYPES = {"daemon", "user", "system"}


def _uuid(value: str | UUID | None) -> UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _validate_choice(value: str, valid: set[str], field: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in valid:
        raise ValueError(f"Invalid {field} '{value}'. Must be one of: {', '.join(sorted(valid))}")
    return normalized


def _normalize_references(references: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for ref in references or []:
        if not isinstance(ref, dict):
            raise ValueError("Each interaction reference must be an object")
        ref_type = _validate_choice(
            str(ref.get("reference_type") or ref.get("type") or "other"),
            VALID_REFERENCE_TYPES,
            "reference_type",
        )
        raw_reference_id = ref.get("reference_id") or ref.get("id")
        reference_id = _uuid(raw_reference_id) if raw_reference_id else None
        label = str(ref.get("label") or ref.get("title") or "").strip() or None
        url = str(ref.get("url") or "").strip() or None
        metadata = _json_dict(ref.get("metadata"))
        if reference_id is None and not label and not url:
            raise ValueError("Interaction reference requires reference_id, label, or url")
        normalized.append(
            {
                "reference_type": ref_type,
                "reference_id": reference_id,
                "label": label[:256] if label else None,
                "url": url,
                "metadata": metadata,
            }
        )
    return normalized


def _serialize_dt(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


class UserInteractionRepository:
    """Persistence for user-facing Lucent interactions and replies."""

    def __init__(self, pool: Pool):
        self.pool = pool

    def _row_to_dict(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["metadata"] = _json_dict(item.get("metadata"))
        return item

    def _message_row_to_dict(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["metadata"] = _json_dict(item.get("metadata"))
        return item

    def _reference_row_to_dict(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["metadata"] = _json_dict(item.get("metadata"))
        return item

    async def has_message_with_llm_id(
        self,
        *,
        interaction_id: str | UUID,
        llm_message_id: str,
        org_id: str | UUID,
    ) -> bool:
        async with scoped_acquire(organization_id=org_id) as conn:
            return bool(
                await conn.fetchval(
                    """SELECT 1
                       FROM user_interaction_messages
                       WHERE interaction_id = $1::uuid
                         AND metadata->>'llm_message_id' = $2
                       LIMIT 1""",
                    str(interaction_id),
                    llm_message_id,
                )
            )

    async def create_interaction(
        self,
        *,
        org_id: str | UUID,
        user_id: str | UUID | None,
        title: str,
        body: str,
        created_by: str | UUID | None = None,
        source: str = "daemon",
        interaction_type: str = "message",
        requires_response: bool = False,
        response_prompt: str | None = None,
        metadata: dict[str, Any] | None = None,
        references: list[dict[str, Any]] | None = None,
        dedupe_key: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Create a new interaction, or return an existing open dedupe match.

        ``dedupe_key`` is intentionally first-class.  Producers that run every
        daemon cycle can send a stable key such as
        ``clarify:<goal-id>:<milestone-index>`` and Lucent will not spam the
        user with repeated open messages.
        """
        source = _validate_choice(source, VALID_INTERACTION_SOURCES, "source")
        if user_id is None:
            # Handoffs are strictly per-user private (Kyle's directive,
            # 2026-09-12): every interaction is owned by a concrete user.
            # A NULL user_id would be an org-wide broadcast row, so it is
            # refused here and by the DB CHECK
            # (ck_user_interactions_user_not_null, migration 113).
            raise ValueError(
                "Interaction user_id is required: handoffs are strictly "
                "per-user private and cannot be created without an owner"
            )
        interaction_type = _validate_choice(
            interaction_type, VALID_INTERACTION_TYPES, "interaction_type"
        )
        initial_status = status or ("waiting_on_user" if requires_response else "open")
        initial_status = _validate_choice(initial_status, VALID_INTERACTION_STATUSES, "status")
        if initial_status in {"resolved", "dismissed"}:
            raise ValueError("New interactions cannot start resolved or dismissed")
        title = str(title or "").strip()
        body = str(body or "").strip()
        if not title:
            raise ValueError("Interaction title is required")
        if not body:
            raise ValueError("Interaction body is required")
        dedupe_key = str(dedupe_key or "").strip() or None
        normalized_refs = _normalize_references(references)
        metadata = _json_dict(metadata)

        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                if dedupe_key:
                    existing = await conn.fetchrow(
                        """SELECT * FROM user_interactions
                           WHERE organization_id = $1::uuid
                             AND user_id IS NOT DISTINCT FROM $2::uuid
                             AND dedupe_key = $3
                             AND status IN ('open', 'waiting_on_user', 'responded')
                           ORDER BY updated_at DESC
                           LIMIT 1""",
                        str(org_id),
                        str(user_id) if user_id else None,
                        dedupe_key,
                    )
                    if existing:
                        detail = await self._get_interaction_detail_locked(
                            conn,
                            str(existing["id"]),
                            str(org_id),
                            user_id=str(user_id) if user_id else None,
                        )
                        if detail:
                            detail["deduplicated"] = True
                            return detail

                now = datetime.now(timezone.utc)
                row = await conn.fetchrow(
                    """INSERT INTO user_interactions (
                           organization_id, user_id, created_by, source,
                           interaction_type, status, title, body,
                           response_prompt, requires_response, dedupe_key,
                           metadata, created_at, updated_at
                       ) VALUES (
                           $1::uuid, $2::uuid, $3::uuid, $4, $5, $6,
                           $7, $8, $9, $10, $11, $12::jsonb, $13, $13
                       ) RETURNING *""",
                    str(org_id),
                    str(user_id) if user_id else None,
                    str(created_by) if created_by else None,
                    source,
                    interaction_type,
                    initial_status,
                    title[:256],
                    body,
                    response_prompt,
                    requires_response,
                    dedupe_key,
                    json.dumps(metadata, default=_serialize_dt),
                    now,
                )
                interaction_id = str(row["id"])
                sender_type = "system" if source == "system" else "daemon"
                await conn.execute(
                    """INSERT INTO user_interaction_messages (
                           interaction_id, sender_type, sender_user_id, body,
                           metadata, created_at
                       ) VALUES ($1::uuid, $2, $3::uuid, $4, $5::jsonb, $6)""",
                    interaction_id,
                    sender_type,
                    str(created_by) if created_by and sender_type == "user" else None,
                    body,
                    json.dumps({"initial": True, "source": source}),
                    now,
                )
                for ref in normalized_refs:
                    await self._insert_reference(conn, interaction_id, ref)

                detail = await self._get_interaction_detail_locked(
                    conn,
                    interaction_id,
                    str(org_id),
                    user_id=str(user_id) if user_id else None,
                )
                if detail:
                    detail["deduplicated"] = False
                    return detail
        raise RuntimeError("Failed to create interaction")

    async def _insert_reference(self, conn, interaction_id: str, ref: dict[str, Any]) -> None:
        await conn.execute(
            """INSERT INTO user_interaction_references (
                   interaction_id, reference_type, reference_id, label, url, metadata
               ) VALUES ($1::uuid, $2, $3::uuid, $4, $5, $6::jsonb)""",
            interaction_id,
            ref["reference_type"],
            str(ref["reference_id"]) if ref.get("reference_id") else None,
            ref.get("label"),
            ref.get("url"),
            json.dumps(ref.get("metadata") or {}, default=_serialize_dt),
        )

    async def list_interactions(
        self,
        *,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        status: str | list[str] | None = None,
        include_resolved: bool = False,
        limit: int = 25,
        offset: int = 0,
        search: str | None = None,
    ) -> dict[str, Any]:
        params: list[Any] = [str(org_id)]
        clauses = ["i.organization_id = $1::uuid"]
        if user_id is not None:
            params.append(str(user_id))
            clauses.append(f"i.user_id = ${len(params)}::uuid")
        # Substring search over the two fields a person remembers. LIKE
        # metacharacters are escaped so a literal "%" cannot match every row.
        if search and search.strip():
            escaped = (
                search.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            params.append(f"%{escaped}%")
            clauses.append(
                f"(i.title ILIKE ${len(params)} ESCAPE '\\'"
                f" OR i.body ILIKE ${len(params)} ESCAPE '\\')"
            )
        if status:
            statuses = [status] if isinstance(status, str) else status
            normalized = [
                _validate_choice(s, VALID_INTERACTION_STATUSES, "status") for s in statuses
            ]
            params.append(normalized)
            clauses.append(f"i.status = ANY(${len(params)}::varchar[])")
        elif not include_resolved:
            clauses.append("i.status NOT IN ('resolved', 'dismissed')")

        where = " AND ".join(clauses)
        count_query = f"SELECT COUNT(*) FROM user_interactions i WHERE {where}"
        viewer_param = None
        if user_id is not None:
            viewer_param = str(user_id)
        params_for_query = list(params)
        params_for_query.extend([viewer_param, limit, offset])
        viewer_idx = len(params) + 1
        limit_idx = len(params) + 2
        offset_idx = len(params) + 3
        query = f"""
            SELECT i.*,
                   COALESCE(msg_stats.message_count, 0)::int AS message_count,
                   COALESCE(ref_stats.reference_count, 0)::int AS reference_count,
                   lm.sender_type AS last_message_sender,
                   lm.body AS last_message_body,
                   lm.created_at AS last_message_at,
                   v.last_viewed_at,
                   (i.requires_response AND i.status = 'waiting_on_user') AS needs_response,
                   ((v.last_viewed_at IS NULL OR v.last_viewed_at < i.updated_at)
                       AND COALESCE(lm.sender_type, 'daemon') <> 'user') AS is_unread
            FROM user_interactions i
            LEFT JOIN LATERAL (
                SELECT COUNT(*) AS message_count
                FROM user_interaction_messages m
                WHERE m.interaction_id = i.id
            ) msg_stats ON TRUE
            LEFT JOIN LATERAL (
                SELECT COUNT(*) AS reference_count
                FROM user_interaction_references r
                WHERE r.interaction_id = i.id
            ) ref_stats ON TRUE
            LEFT JOIN LATERAL (
                SELECT m.sender_type, m.body, m.created_at
                FROM user_interaction_messages m
                WHERE m.interaction_id = i.id
                ORDER BY m.created_at DESC, m.id DESC
                LIMIT 1
            ) lm ON TRUE
            LEFT JOIN user_interaction_views v
              ON v.interaction_id = i.id
             AND v.user_id = ${viewer_idx}::uuid
            WHERE {where}
            ORDER BY
                CASE WHEN i.requires_response AND i.status = 'waiting_on_user' THEN 0 ELSE 1 END,
                CASE WHEN (v.last_viewed_at IS NULL OR v.last_viewed_at < i.updated_at)
                          AND COALESCE(lm.sender_type, 'daemon') <> 'user'
                     THEN 0 ELSE 1 END,
                i.updated_at DESC,
                i.created_at DESC
            LIMIT ${limit_idx} OFFSET ${offset_idx}
        """
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            total = await conn.fetchval(count_query, *params)
            rows = await conn.fetch(query, *params_for_query)
        return {
            "items": [self._row_to_dict(row) for row in rows],
            "total_count": int(total or 0),
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(rows) < int(total or 0),
        }

    async def count_attention_needed(
        self,
        *,
        org_id: str | UUID,
        user_id: str | UUID,
    ) -> int:
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            count = await conn.fetchval(
                """SELECT COUNT(*)
                   FROM user_interactions i
                   LEFT JOIN user_interaction_views v
                     ON v.interaction_id = i.id
                    AND v.user_id = $2::uuid
                   LEFT JOIN LATERAL (
                       SELECT m.sender_type
                       FROM user_interaction_messages m
                       WHERE m.interaction_id = i.id
                       ORDER BY m.created_at DESC, m.id DESC
                       LIMIT 1
                   ) lm ON TRUE
                   WHERE i.organization_id = $1::uuid
                     AND i.user_id = $2::uuid
                     AND i.status IN ('open', 'waiting_on_user', 'responded')
                     AND (
                         (i.requires_response AND i.status = 'waiting_on_user')
                         OR (
                             (v.last_viewed_at IS NULL OR v.last_viewed_at < i.updated_at)
                             AND COALESCE(lm.sender_type, 'daemon') <> 'user'
                         )
                     )""",
                str(org_id),
                str(user_id),
            )
        return int(count or 0)

    async def get_interaction(
        self,
        interaction_id: str | UUID,
        org_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
    ) -> dict[str, Any] | None:
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            return await self._get_interaction_detail_locked(
                conn,
                str(interaction_id),
                str(org_id),
                user_id=str(user_id) if user_id else None,
            )

    async def _get_interaction_detail_locked(
        self,
        conn,
        interaction_id: str,
        org_id: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        params: list[Any] = [interaction_id, org_id]
        user_clause = ""
        if user_id is not None:
            params.append(user_id)
            user_clause = f" AND user_id = ${len(params)}::uuid"
        row = await conn.fetchrow(
            f"""SELECT * FROM user_interactions
                WHERE id = $1::uuid
                  AND organization_id = $2::uuid
                  {user_clause}""",
            *params,
        )
        if not row:
            return None
        interaction = self._row_to_dict(row)
        message_rows = await conn.fetch(
            """SELECT * FROM user_interaction_messages
               WHERE interaction_id = $1::uuid
               ORDER BY created_at, id""",
            interaction_id,
        )
        reference_rows = await conn.fetch(
            """SELECT * FROM user_interaction_references
               WHERE interaction_id = $1::uuid
               ORDER BY created_at, id""",
            interaction_id,
        )
        interaction["messages"] = [self._message_row_to_dict(r) for r in message_rows]
        interaction["references"] = [self._reference_row_to_dict(r) for r in reference_rows]
        interaction["message_count"] = len(interaction["messages"])
        interaction["reference_count"] = len(interaction["references"])
        return interaction

    async def add_message(
        self,
        *,
        interaction_id: str | UUID,
        org_id: str | UUID,
        sender_type: str,
        body: str,
        sender_user_id: str | UUID | None = None,
        metadata: dict[str, Any] | None = None,
        preserve_status: bool = False,
    ) -> dict[str, Any]:
        """Append one message to an interaction thread.

        ``preserve_status`` is for a message that continues the conversation
        rather than starting a new turn — Lucent's reply inside the Handoff
        chat. Without it a daemon-authored message always re-arms
        ``requires_response``, so answering inside the thread would show the
        Handoff as "waiting for you" again the moment Lucent replied.
        """
        sender_type = _validate_choice(sender_type, VALID_SENDER_TYPES, "sender_type")
        body = str(body or "").strip()
        if not body:
            raise ValueError("Message body is required")
        now = datetime.now(timezone.utc)
        metadata = _json_dict(metadata)
        async with scoped_acquire(organization_id=org_id) as conn:
            async with conn.transaction():
                existing = await conn.fetchrow(
                    """SELECT * FROM user_interactions
                       WHERE id = $1::uuid AND organization_id = $2::uuid
                       FOR UPDATE""",
                    str(interaction_id),
                    str(org_id),
                )
                if not existing:
                    raise ValueError("Interaction not found")
                if existing["status"] in {"resolved", "dismissed"} and sender_type != "system":
                    raise ValueError("Interaction is closed")
                await conn.execute(
                    """INSERT INTO user_interaction_messages (
                           interaction_id, sender_type, sender_user_id, body,
                           metadata, created_at
                       ) VALUES ($1::uuid, $2, $3::uuid, $4, $5::jsonb, $6)""",
                    str(interaction_id),
                    sender_type,
                    str(sender_user_id) if sender_user_id else None,
                    body,
                    json.dumps(metadata, default=_serialize_dt),
                    now,
                )
                if sender_type == "user":
                    await conn.execute(
                        """UPDATE user_interactions
                           SET status = CASE
                                   WHEN status IN ('open', 'waiting_on_user') THEN 'responded'
                                   ELSE status
                               END,
                               first_response_at = COALESCE(first_response_at, $3),
                               last_response_at = $3,
                               updated_at = $3
                           WHERE id = $1::uuid AND organization_id = $2::uuid""",
                        str(interaction_id),
                        str(org_id),
                        now,
                    )
                elif sender_type in {"daemon", "system"}:
                    if preserve_status:
                        await conn.execute(
                            """UPDATE user_interactions
                               SET updated_at = $3
                               WHERE id = $1::uuid AND organization_id = $2::uuid""",
                            str(interaction_id),
                            str(org_id),
                            now,
                        )
                    else:
                        await conn.execute(
                            """UPDATE user_interactions
                               SET status = CASE
                                       WHEN status IN ('resolved', 'dismissed') THEN status
                                       WHEN requires_response THEN 'waiting_on_user'
                                       ELSE 'open'
                                   END,
                                   updated_at = $3
                               WHERE id = $1::uuid AND organization_id = $2::uuid""",
                            str(interaction_id),
                            str(org_id),
                            now,
                        )
                detail = await self._get_interaction_detail_locked(
                    conn,
                    str(interaction_id),
                    str(org_id),
                )
                if detail:
                    return detail
        raise RuntimeError("Failed to add interaction message")

    async def mark_viewed(
        self,
        *,
        interaction_id: str | UUID,
        org_id: str | UUID,
        user_id: str | UUID,
    ) -> dict[str, Any] | None:
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            row = await conn.fetchrow(
                """INSERT INTO user_interaction_views (
                       interaction_id, user_id, organization_id,
                       first_viewed_at, last_viewed_at
                   )
                   SELECT id, $3::uuid, organization_id, NOW(), NOW()
                   FROM user_interactions
                   WHERE id = $1::uuid
                     AND organization_id = $2::uuid
                     AND user_id = $3::uuid
                   ON CONFLICT (interaction_id, user_id)
                   DO UPDATE SET last_viewed_at = EXCLUDED.last_viewed_at
                   RETURNING *""",
                str(interaction_id),
                str(org_id),
                str(user_id),
            )
        return dict(row) if row else None

    async def resolve_interaction(
        self,
        *,
        interaction_id: str | UUID,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        return await self._close_interaction(
            interaction_id=interaction_id,
            org_id=org_id,
            user_id=user_id,
            status="resolved",
            timestamp_column="resolved_at",
            note=note,
        )

    async def dismiss_interaction(
        self,
        *,
        interaction_id: str | UUID,
        org_id: str | UUID,
        user_id: str | UUID | None = None,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        return await self._close_interaction(
            interaction_id=interaction_id,
            org_id=org_id,
            user_id=user_id,
            status="dismissed",
            timestamp_column="dismissed_at",
            note=note,
        )

    async def _close_interaction(
        self,
        *,
        interaction_id: str | UUID,
        org_id: str | UUID,
        user_id: str | UUID | None,
        status: str,
        timestamp_column: str,
        note: str | None,
    ) -> dict[str, Any] | None:
        if status not in {"resolved", "dismissed"}:
            raise ValueError("Closed status must be resolved or dismissed")
        now = datetime.now(timezone.utc)
        params: list[Any] = [str(interaction_id), str(org_id), now, status]
        user_clause = ""
        if user_id is not None:
            params.append(str(user_id))
            user_clause = f" AND user_id = ${len(params)}::uuid"
        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                updated = await conn.fetchrow(
                    f"""UPDATE user_interactions
                        SET status = $4,
                            {timestamp_column} = $3,
                            updated_at = $3
                        WHERE id = $1::uuid
                          AND organization_id = $2::uuid
                          {user_clause}
                        RETURNING *""",
                    *params,
                )
                if not updated:
                    return None
                if note:
                    await conn.execute(
                        """INSERT INTO user_interaction_messages (
                               interaction_id, sender_type, sender_user_id, body,
                               metadata, created_at
                           ) VALUES ($1::uuid, 'system', $2::uuid, $3, $4::jsonb, $5)""",
                        str(interaction_id),
                        str(user_id) if user_id else None,
                        note.strip(),
                        json.dumps({"status_transition": status}),
                        now,
                    )
                detail = await self._get_interaction_detail_locked(
                    conn,
                    str(interaction_id),
                    str(org_id),
                )
                return detail

    async def close_interactions_bulk(
        self,
        *,
        interaction_ids: list[str | UUID],
        org_id: str | UUID,
        user_id: str | UUID,
        status: str,
    ) -> dict[str, Any]:
        """Close many handoffs for one user, reporting per-item outcomes.

        Every read and write is scoped by BOTH ``organization_id`` and the
        effective ``user_id``, so an id owned by another user (or in another
        organization) is indistinguishable from an id that does not exist:
        both are reported ``not_found``. An id already in ``status`` is
        reported ``unchanged`` rather than treated as an error, so retries are
        safe and callers can report partial success honestly.

        ``status`` is validated against ``VALID_INTERACTION_STATUSES`` (the
        schema's real status enum) and then restricted to
        ``CLOSE_INTERACTION_STATUSES``; an unknown or non-close value raises
        ``ValueError`` instead of writing anything.
        """
        normalized = _validate_choice(status, VALID_INTERACTION_STATUSES, "status")
        if normalized not in CLOSE_INTERACTION_STATUSES:
            raise ValueError(
                f"Status '{status}' is not a close status. Must be one of: "
                f"{', '.join(sorted(CLOSE_INTERACTION_STATUSES))}"
            )
        if not interaction_ids:
            raise ValueError("At least one interaction id is required")
        if len(interaction_ids) > MAX_BULK_CLOSE_INTERACTIONS:
            raise ValueError(
                f"At most {MAX_BULK_CLOSE_INTERACTIONS} interactions can be "
                "closed at once"
            )

        # Preserve the caller's order and original strings for reporting while
        # dropping exact duplicates. A value that is not a UUID can never match
        # a row, so it is reported not_found instead of being cast in SQL.
        ordered: list[tuple[str, UUID | None]] = []
        seen: set[str] = set()
        for raw in interaction_ids:
            original = str(raw)
            if original in seen:
                continue
            seen.add(original)
            try:
                ordered.append((original, _uuid(original)))
            except (TypeError, ValueError, AttributeError):
                ordered.append((original, None))

        scoped_ids = [parsed for _, parsed in ordered if parsed is not None]
        timestamp_column = "resolved_at" if normalized == "resolved" else "dismissed_at"

        async with scoped_acquire(organization_id=org_id, user_id=user_id) as conn:
            async with conn.transaction():
                current: dict[str, str] = {}
                if scoped_ids:
                    rows = await conn.fetch(
                        """SELECT id::text AS id, status
                           FROM user_interactions
                           WHERE organization_id = $1::uuid
                             AND user_id = $2::uuid
                             AND id = ANY($3::uuid[])""",
                        str(org_id),
                        str(user_id),
                        scoped_ids,
                    )
                    current = {row["id"]: row["status"] for row in rows}

                to_update = [
                    parsed
                    for _, parsed in ordered
                    if parsed is not None
                    and current.get(str(parsed)) not in (None, normalized)
                ]
                updated_ids: set[str] = set()
                if to_update:
                    now = datetime.now(timezone.utc)
                    rows = await conn.fetch(
                        f"""UPDATE user_interactions
                            SET status = $3,
                                {timestamp_column} = $4,
                                updated_at = $4
                            WHERE organization_id = $1::uuid
                              AND user_id = $2::uuid
                              AND id = ANY($5::uuid[])
                              AND status <> $3
                            RETURNING id::text AS id""",
                        str(org_id),
                        str(user_id),
                        normalized,
                        now,
                        to_update,
                    )
                    updated_ids = {row["id"] for row in rows}

                results: list[dict[str, Any]] = []
                for original, parsed in ordered:
                    if parsed is None or str(parsed) not in current:
                        outcome = "not_found"
                    elif current[str(parsed)] == normalized:
                        outcome = "unchanged"
                    elif str(parsed) in updated_ids:
                        outcome = "updated"
                    else:
                        # Found and not already closed, but the guarded UPDATE
                        # did not touch it: a concurrent writer moved it to the
                        # target status between the read and the write.
                        outcome = "unchanged"
                    results.append({"id": original, "outcome": outcome})

                summary = {"updated": 0, "unchanged": 0, "not_found": 0}
                for item in results:
                    summary[item["outcome"]] += 1
                return {
                    "status": normalized,
                    "results": results,
                    "summary": summary,
                }
