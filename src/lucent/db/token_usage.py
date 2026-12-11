"""Provider-reported LLM token usage persistence and reporting."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from asyncpg import Pool
from lucent.db.pool import scoped_acquire


def _uuid(value: str | UUID | None) -> UUID | None:
    return UUID(str(value)) if value else None


class TokenUsageRepository:
    """Append-only usage ledger with organization-scoped aggregations."""

    def __init__(self, pool: Pool):
        self.pool = pool

    async def record(
        self,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None,
        session_id: str | UUID | None,
        turn_id: str | UUID | None,
        message_id: str | UUID | None,
        model: str,
        engine: str,
        usage: dict[str, Any],
    ) -> dict[str, Any]:
        values = {
            key: max(0, int(usage.get(key) or 0))
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
            )
        }
        async with scoped_acquire(organization_id=organization_id, user_id=user_id) as conn:
            row = await conn.fetchrow(
                """INSERT INTO llm_token_usage (
                       organization_id, user_id, session_id, turn_id, message_id,
                       model, engine, provider_call_id, input_tokens, output_tokens,
                       cache_read_tokens, cache_write_tokens, reasoning_tokens, provider_metadata
                   ) VALUES (
                       $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb
                   ) ON CONFLICT (session_id, provider_call_id)
                     WHERE session_id IS NOT NULL AND provider_call_id IS NOT NULL
                     DO NOTHING
                   RETURNING *""",
                _uuid(organization_id),
                _uuid(user_id),
                _uuid(session_id),
                _uuid(turn_id),
                _uuid(message_id),
                model[:128],
                engine[:32],
                usage.get("provider_call_id"),
                values["input_tokens"],
                values["output_tokens"],
                values["cache_read_tokens"],
                values["cache_write_tokens"],
                values["reasoning_tokens"],
                usage.get("provider_metadata") or {},
            )
        return dict(row) if row else {}

    async def get_session_usage(
        self,
        session_id: str | UUID,
        *,
        organization_id: str | UUID,
        user_id: str | UUID | None = None,
    ) -> dict[str, Any]:
        """Context currently occupied by one chat session, plus its latest call.

        ``context_tokens`` is the conversation's real footprint: the input its
        most recent turn opened with (system prompt + replayed transcript +
        that turn's message) plus the output that turn finished with. That is
        what the next turn will re-send, so the context indicator measures the
        conversation rather than one in-flight provider call.

        Measuring the single newest call instead makes the number move for
        reasons that have nothing to do with the conversation: a mid-turn tool
        round inflates it, and the first call of the next turn deflates it
        because tool-round text is not part of the replayed transcript. The bar
        then appears to run backwards with no compression involved.

        Non-conversational rows are excluded. The auto-model-selection arbiter
        is ledgered into the same session with ``engine='decision'`` and a few
        hundred prompt tokens; treated as context, it would collapse the
        indicator to ~0.5k as though the conversation had been reset.
        """
        clauses = ["session_id = $1", "organization_id = $2", "engine <> 'decision'"]
        params: list[Any] = [_uuid(session_id), _uuid(organization_id)]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"user_id = ${len(params)}")
        sql = f"""
            WITH conversation AS (
                SELECT turn_id, created_at, input_tokens, output_tokens,
                       cache_read_tokens, cache_write_tokens, reasoning_tokens, model
                FROM llm_token_usage
                WHERE {" AND ".join(clauses)}
            ),
            latest_turn AS (
                SELECT turn_id, max(created_at) AS last_at
                FROM conversation
                GROUP BY turn_id
                ORDER BY last_at DESC
                LIMIT 1
            ),
            turn_rows AS (
                SELECT c.* FROM conversation c
                WHERE c.turn_id IS NOT DISTINCT FROM (
                    SELECT turn_id FROM latest_turn
                )
            )
            SELECT (array_agg(input_tokens ORDER BY created_at ASC))[1]
                       AS turn_opening_input_tokens,
                   (array_agg(output_tokens ORDER BY created_at DESC))[1]
                       AS turn_final_output_tokens,
                   count(*) AS call_count,
                   (array_agg(input_tokens ORDER BY created_at DESC))[1]
                       AS input_tokens,
                   (array_agg(output_tokens ORDER BY created_at DESC))[1]
                       AS output_tokens,
                   (array_agg(cache_read_tokens ORDER BY created_at DESC))[1]
                       AS cache_read_tokens,
                   (array_agg(cache_write_tokens ORDER BY created_at DESC))[1]
                       AS cache_write_tokens,
                   (array_agg(reasoning_tokens ORDER BY created_at DESC))[1]
                       AS reasoning_tokens,
                   (array_agg(model ORDER BY created_at DESC))[1] AS model,
                   max(created_at) AS created_at
            FROM turn_rows
        """
        async with scoped_acquire(organization_id=organization_id, user_id=user_id) as conn:
            row = await conn.fetchrow(sql, *params)
        if not row or not row["call_count"]:
            return {}
        usage = dict(row)
        usage["context_tokens"] = int(usage.get("turn_opening_input_tokens") or 0) + int(
            usage.get("turn_final_output_tokens") or 0
        )
        return usage

    async def get_report(
        self,
        organization_id: str | UUID,
        *,
        user_id: str | UUID | None = None,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
    ) -> dict[str, Any]:
        params: list[Any] = [_uuid(organization_id)]
        clauses = ["organization_id = $1"]
        if user_id is not None:
            params.append(_uuid(user_id))
            clauses.append(f"user_id = ${len(params)}")
        if starts_at is not None:
            params.append(starts_at)
            clauses.append(f"created_at >= ${len(params)}")
        if ends_at is not None:
            params.append(ends_at)
            clauses.append(f"created_at < ${len(params)}")
        where = " AND ".join(clauses)
        summary_sql = f"""
            SELECT COUNT(*) AS call_count,
                   COALESCE(SUM(input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(GREATEST(input_tokens - cache_read_tokens, 0)), 0)
                       AS uncached_input_tokens,
                   COALESCE(SUM(output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                   COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                   COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens
            FROM llm_token_usage WHERE {where}
        """
        model_sql = f"""
            SELECT model, engine, COUNT(*) AS call_count,
                   COALESCE(SUM(input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(GREATEST(input_tokens - cache_read_tokens, 0)), 0)
                       AS uncached_input_tokens,
                   COALESCE(SUM(output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                   COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                   COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens
            FROM llm_token_usage WHERE {where}
            GROUP BY model, engine
            ORDER BY SUM(input_tokens) + SUM(output_tokens) DESC, model
        """
        user_model_sql = f"""
            SELECT u.user_id, COALESCE(users.display_name, users.email, 'Deleted user')
                       AS user_name, u.model, u.engine, u.call_count, u.input_tokens,
                   u.uncached_input_tokens, u.output_tokens, u.cache_read_tokens,
                   u.cache_write_tokens,
                   u.reasoning_tokens
            FROM (
                SELECT user_id, model, engine, COUNT(*) AS call_count,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(GREATEST(input_tokens - cache_read_tokens, 0)), 0)
                           AS uncached_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens
                FROM llm_token_usage WHERE {where}
                GROUP BY user_id, model, engine
            ) u LEFT JOIN users ON users.id = u.user_id
            ORDER BY u.input_tokens + u.output_tokens DESC, user_name, u.model
        """
        async with scoped_acquire(organization_id=organization_id, user_id=user_id) as conn:
            summary = await conn.fetchrow(summary_sql, *params)
            models = await conn.fetch(model_sql, *params)
            user_models = await conn.fetch(user_model_sql, *params)
        return {
            "summary": dict(summary),
            "by_model": [dict(row) for row in models],
            "by_user_model": [dict(row) for row in user_models],
        }
