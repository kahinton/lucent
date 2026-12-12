"""Per-session input queue drained by the chat turn executor.

One mechanism for every turn. An HTTP message and a background event are both
rows here; the executor drains them identically. That is the whole point: the
conversation no longer has a "user turns" path and a separate, crippled
"reporting" path.

Ordering is per-session and assigned at insert time under an advisory lock, so
two producers (a person typing and a request settling) cannot interleave their
rows out of order.

A row is *claimed* when its turn starts and *completed* when that turn reaches a
terminal state. A claimed row that never completes is recoverable after a
restart -- the same contract as an unfinished ``llm_turns`` row.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from asyncpg import Pool

from lucent.db.pool import scoped_acquire_on

# Advisory-lock namespace for per-session sequence assignment ("LINB").
INBOX_LOCK_NAMESPACE = 0x4C494E42

VALID_INBOX_KINDS = frozenset({"user", "system"})


def _uuid(value: str | UUID | None) -> UUID | None:
    return UUID(str(value)) if value else None


class SessionInboxRepository:
    """Append-only input queue for one session at a time."""

    def __init__(self, pool: Pool):
        self.pool = pool

    async def enqueue(
        self,
        session_id: str | UUID,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
        kind: str = "user",
        source: str = "",
        content: str = "",
        metadata: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        """Append one input row and return it.

        ``sequence`` is assigned inside the transaction under a per-session
        advisory lock so a burst from concurrent producers keeps the order it
        was accepted in.

        ``dedupe_key`` makes the call idempotent per session. A background
        outcome reaches this queue from a notification, from the catch-up sweep,
        and potentially from both in the same instant; without a key each copy
        would start its own turn and the conversation would repeat itself. When
        the key is already present the existing row is returned unchanged, so a
        caller cannot tell a fresh insert from a replay -- which is exactly the
        contract an at-least-once delivery needs.
        """
        if kind not in VALID_INBOX_KINDS:
            raise ValueError(f"Invalid inbox kind: {kind!r}")
        key = (str(dedupe_key).strip() or None) if dedupe_key else None
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1, hashtext($2)::int)",
                    INBOX_LOCK_NAMESPACE,
                    str(session_id),
                )
                if key is not None:
                    existing = await conn.fetchrow(
                        """SELECT * FROM llm_session_inbox
                            WHERE session_id = $1 AND dedupe_key = $2""",
                        _uuid(session_id),
                        key[:200],
                    )
                    if existing is not None:
                        return dict(existing)
                row = await conn.fetchrow(
                    """INSERT INTO llm_session_inbox (
                           organization_id, session_id, user_id, sequence,
                           kind, source, content, metadata, dedupe_key
                       ) VALUES (
                           $1, $2, $3,
                           COALESCE(
                               (SELECT MAX(sequence) FROM llm_session_inbox
                                 WHERE session_id = $2),
                               0
                           ) + 1,
                           $4, $5, $6, $7::jsonb, $8
                       )
                       RETURNING *""",
                    _uuid(organization_id),
                    _uuid(session_id),
                    _uuid(user_id),
                    kind,
                    str(source or "")[:64],
                    str(content or ""),
                    metadata or {},
                    key[:200] if key else None,
                )
        return dict(row)

    async def next_pending(
        self,
        session_id: str | UUID,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
    ) -> dict[str, Any] | None:
        """Oldest unclaimed row for this session, or ``None`` when idle."""
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            row = await conn.fetchrow(
                """SELECT * FROM llm_session_inbox
                    WHERE session_id = $1
                      AND organization_id = $2
                      AND claimed_at IS NULL
                      AND completed_at IS NULL
                    ORDER BY sequence
                    LIMIT 1""",
                _uuid(session_id),
                _uuid(organization_id),
            )
        return dict(row) if row else None

    async def claim(
        self,
        inbox_id: str | UUID,
        *,
        organization_id: str | UUID,
        turn_id: str | UUID | None = None,
        user_id: str | UUID | None = None,
    ) -> dict[str, Any] | None:
        """Mark a row claimed by the turn about to run it.

        Conditional on the row still being unclaimed, so two executors racing
        for the same session cannot both win. ``None`` means someone else took
        it.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            row = await conn.fetchrow(
                """UPDATE llm_session_inbox
                      SET claimed_at = NOW(),
                          turn_id = COALESCE($3, turn_id)
                    WHERE id = $1
                      AND organization_id = $2
                      AND claimed_at IS NULL
                      AND completed_at IS NULL
                    RETURNING *""",
                _uuid(inbox_id),
                _uuid(organization_id),
                _uuid(turn_id),
            )
        return dict(row) if row else None

    async def attach_turn(
        self,
        inbox_id: str | UUID,
        *,
        turn_id: str | UUID,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
    ) -> None:
        """Record which turn a claimed row produced.

        Separate from :meth:`claim` because the turn id does not exist until the
        turn has been built, which is after the claim. Recovery needs it: a row
        whose turn is still active in the ledger must not be reclaimed, and that
        link lives only here.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            await conn.execute(
                """UPDATE llm_session_inbox
                      SET turn_id = $3
                    WHERE id = $1 AND organization_id = $2""",
                _uuid(inbox_id),
                _uuid(organization_id),
                _uuid(turn_id),
            )

    async def complete(
        self,
        inbox_id: str | UUID,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
    ) -> None:
        """Mark a claimed row finished, releasing the session for the next one.

        Idempotent: completing an already-completed row is a no-op, so a turn
        that finishes twice (a resume racing a retry) cannot corrupt ordering.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            await conn.execute(
                """UPDATE llm_session_inbox
                      SET completed_at = COALESCE(completed_at, NOW())
                    WHERE id = $1 AND organization_id = $2""",
                _uuid(inbox_id),
                _uuid(organization_id),
            )

    async def release(
        self,
        inbox_id: str | UUID,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
    ) -> None:
        """Un-claim a row without completing it.

        Used when a turn could not start at all (no model access, a validation
        failure). The row stays pending so the next drain can try it rather than
        the input being silently swallowed.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            await conn.execute(
                """UPDATE llm_session_inbox
                      SET claimed_at = NULL, turn_id = NULL
                    WHERE id = $1 AND organization_id = $2 AND completed_at IS NULL""",
                _uuid(inbox_id),
                _uuid(organization_id),
            )

    async def pending_count(
        self,
        session_id: str | UUID,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
    ) -> int:
        """How many rows are still owed a turn (claimed or not)."""
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            value = await conn.fetchval(
                """SELECT COUNT(*) FROM llm_session_inbox
                    WHERE session_id = $1
                      AND organization_id = $2
                      AND completed_at IS NULL""",
                _uuid(session_id),
                _uuid(organization_id),
            )
        return int(value or 0)

    async def reclaim_stale(
        self,
        *,
        organization_id: str | UUID,
        older_than_seconds: int,
        user_id: str | UUID | None = None,
    ) -> int:
        """Un-claim rows whose turn died, returning how many were reclaimed.

        Mirrors turn-ledger reconciliation: a claimed row with no live turn is
        input that would otherwise be stuck behind the queue head forever.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            result = await conn.execute(
                """UPDATE llm_session_inbox i
                      SET claimed_at = NULL, turn_id = NULL
                    WHERE i.organization_id = $1
                      AND i.completed_at IS NULL
                      AND i.claimed_at IS NOT NULL
                      AND i.claimed_at < NOW() - make_interval(secs => $2)
                      AND NOT EXISTS (
                          SELECT 1 FROM llm_turns t
                           WHERE t.id = i.turn_id
                             AND t.status IN ('queued', 'running')
                      )""",
                _uuid(organization_id),
                int(older_than_seconds),
            )
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0


__all__ = [
    "INBOX_LOCK_NAMESPACE",
    "VALID_INBOX_KINDS",
    "SessionInboxRepository",
]
