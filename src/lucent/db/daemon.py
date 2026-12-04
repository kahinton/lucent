"""Connection-scoped repository for daemon service operations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lucent.constants import DECOMPOSITION_LOCK_NAMESPACE

if TYPE_CHECKING:
    # Annotation-only (``from __future__ import annotations`` makes the hint a
    # string). An eager import here would break under stubbed asyncpg — e.g.
    # tests that stub it down to just ``connect``.
    from asyncpg import Connection


class DaemonRepository:
    """Encapsulate SQL used by the daemon's direct connection paths."""

    def __init__(self, conn: Connection):
        self.conn = conn

    async def resolve_organization(self, organization: str) -> dict[str, Any] | None:
        row = await self.conn.fetchrow(
            "SELECT id, name FROM organizations "
            "WHERE id::text = $1 OR name = $1 LIMIT 1",
            organization,
        )
        return dict(row) if row else None

    async def list_organizations_except(self, system_org_name: str) -> list[dict[str, Any]]:
        rows = await self.conn.fetch(
            "SELECT id, name FROM organizations WHERE name <> $1 ORDER BY created_at",
            system_org_name,
        )
        return [dict(row) for row in rows]

    async def set_daemon_scope(self, organization_id: str) -> None:
        await self.conn.execute(
            "SELECT set_config('app.user_id', '', false), "
            "set_config('app.org_id', $1, false), "
            "set_config('app.role', 'daemon', false);",
            organization_id,
        )

    async def set_organization_scope(self, organization_id: str) -> None:
        await self.conn.execute(
            "SELECT set_config('app.org_id', $1, false);",
            organization_id,
        )

    async def revoke_active_daemon_key(self, user_id: str, key_name: str) -> None:
        await self.conn.execute(
            "UPDATE api_keys SET is_active = false, revoked_at = NOW() "
            "WHERE user_id = $1 AND name = $2 AND revoked_at IS NULL",
            user_id,
            key_name,
        )

    async def prune_revoked_daemon_keys(self, user_id: str) -> None:
        await self.conn.execute(
            "DELETE FROM api_keys WHERE user_id = $1 "
            "AND name LIKE 'daemon-%' AND revoked_at IS NOT NULL "
            "AND id NOT IN ("
            "  SELECT id FROM api_keys WHERE user_id = $1 "
            "  AND name LIKE 'daemon-%' AND revoked_at IS NOT NULL "
            "  ORDER BY revoked_at DESC LIMIT 5"
            ")",
            user_id,
        )

    async def create_daemon_key(
        self,
        user_id: str,
        organization_id: str,
        name: str,
        key_prefix: str,
        key_hash: str,
        *,
        scopes: list[str],
        ttl_hours: int,
    ) -> dict[str, Any]:
        row = await self.conn.fetchrow(
            "INSERT INTO api_keys "
            "(user_id, organization_id, name, key_prefix, key_hash, scopes, expires_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, NOW() + INTERVAL '1 hour' * $7) "
            "RETURNING id, expires_at",
            user_id,
            organization_id,
            name,
            key_prefix,
            key_hash,
            scopes,
            ttl_hours,
        )
        return dict(row)

    async def revoke_api_key(self, key_id: str) -> None:
        await self.conn.execute(
            "UPDATE api_keys SET is_active = false, revoked_at = NOW() "
            "WHERE id = $1 AND revoked_at IS NULL",
            key_id,
        )

    async def create_scoped_key(
        self,
        user_id: str,
        organization_id: str,
        name: str,
        key_prefix: str,
        key_hash: str,
        *,
        scopes: list[str],
        ttl_minutes: int,
        memory_scope: str,
        memory_scope_user_id: str | None,
    ) -> dict[str, Any]:
        row = await self.conn.fetchrow(
            "INSERT INTO api_keys "
            "(user_id, organization_id, name, key_prefix, key_hash, scopes, "
            " expires_at, memory_scope, memory_scope_user_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, NOW() + INTERVAL '1 minute' * $7, $8, $9) "
            "RETURNING id, expires_at",
            user_id,
            organization_id,
            name,
            key_prefix,
            key_hash,
            scopes,
            ttl_minutes,
            memory_scope,
            memory_scope_user_id,
        )
        return dict(row)

    async def get_request_owner_context(
        self,
        *,
        user_id: str,
        organization_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        user_row = await self.conn.fetchrow(
            """
            SELECT id, organization_id, display_name, email, role
            FROM users
            WHERE id = $1::uuid AND organization_id = $2::uuid
            """,
            user_id,
            organization_id,
        )
        memory_row = await self.conn.fetchrow(
            """
            SELECT id, username, type, content, tags, importance, metadata,
                   created_at, updated_at, user_id, organization_id
            FROM memories
            WHERE type = 'individual'
              AND deleted_at IS NULL
              AND user_id = $1::uuid
              AND organization_id = $2::uuid
            """,
            user_id,
            organization_id,
        )
        return (
            dict(user_row) if user_row else None,
            dict(memory_row) if memory_row else None,
        )

    async def list_backfill_decomposition_requests(
        self,
        organization_id: str,
        *,
        min_age_seconds: int,
        request_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Requests the decomposition backfill should turn into tasks.

        Same eligibility predicate as ``request_is_still_undecomposed``:
        a request still mid-queue (non-terminal status, no tasks yet) plus
        an age window so we don't race a planner that is about to
        decompose it itself.
        """
        conditions = [
            "r.organization_id = $1::uuid",
            "r.approval_status IN ('pending_approval', 'auto_approved', 'approved')",
            "r.status IN ('pending', 'in_progress')",
            # Only planner-owned requests may be decomposed by the composer.
            # An 'author' request was deliberately decomposed by the caller that
            # created it; re-decomposing would double the plan (migration 143).
            "r.decomposition_mode = 'planner'",
            "NOT EXISTS (SELECT 1 FROM tasks t WHERE t.request_id = r.id)",
            "r.created_at <= now() - make_interval(secs => $2)",
        ]
        params: list[str | int] = [organization_id, min_age_seconds]
        if request_id:
            params.append(request_id)
            conditions.append(f"r.id = ${len(params)}::uuid")
        rows = await self.conn.fetch(
            f"""
            SELECT id::text AS request_id, created_by::text AS created_by,
                   title, description, target_repo, target_paths,
                   goal_milestone_index, backend_id, requested_model, created_at
            FROM requests r
            WHERE {' AND '.join(conditions)}
            ORDER BY created_at
            """,
            *params,
        )
        return [dict(row) for row in rows]

    async def acquire_decomposition_lock(self, request_id: str) -> bool:
        return bool(
            await self.conn.fetchval(
                "SELECT pg_try_advisory_lock($1, hashtext($2)::int)",
                DECOMPOSITION_LOCK_NAMESPACE,
                request_id,
            )
        )

    async def request_is_still_undecomposed(self, request_id: str) -> bool:
        return bool(
            await self.conn.fetchval(
                """
                SELECT 1
                FROM requests r
                WHERE r.id = $1::uuid
                  AND r.approval_status IN ('pending_approval', 'auto_approved', 'approved')
                  AND r.status IN ('pending', 'in_progress')
                  AND r.decomposition_mode = 'planner'
                  AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.request_id = r.id)
                """,
                request_id,
            )
        )

    async def release_decomposition_lock(self, request_id: str) -> None:
        await self.conn.execute(
            "SELECT pg_advisory_unlock($1, hashtext($2)::int)",
            DECOMPOSITION_LOCK_NAMESPACE,
            request_id,
        )

    async def get_terminal_request_status(self, request_id: str) -> str | None:
        row = await self.conn.fetchrow(
            """
            SELECT status FROM requests
            WHERE id = $1::uuid
              AND status IN ('cancelled', 'completed', 'failed')
            """,
            request_id,
        )
        return str(row["status"]) if row else None

    async def count_tasks_for_request(self, request_id: str) -> int:
        count = await self.conn.fetchval(
            "SELECT COUNT(*) FROM tasks WHERE request_id = $1::uuid",
            request_id,
        )
        return int(count or 0)

    async def get_review_requester(
        self,
        requester_user_id: str,
        org_id: str,
    ) -> dict[str, Any] | None:
        row = await self.conn.fetchrow(
            "SELECT id::text AS id, role, external_id "
            "FROM users "
            "WHERE id = $1::uuid AND organization_id = $2::uuid",
            requester_user_id,
            org_id,
        )
        return dict(row) if row else None

    async def get_review_human_owner(self, org_id: str) -> dict[str, Any] | None:
        row = await self.conn.fetchrow(
            "SELECT id::text AS id FROM users "
            "WHERE organization_id = $1::uuid "
            "  AND is_active = true "
            "  AND role IN ('owner', 'admin') "
            "  AND COALESCE(external_id, '') NOT LIKE 'daemon-service:%' "
            "ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, created_at "
            "LIMIT 1",
            org_id,
        )
        return dict(row) if row else None

    async def get_github_credential(
        self,
        *,
        organization_id: str,
        owner_user_id: str,
    ) -> dict[str, Any] | None:
        row = await self.conn.fetchrow(
            """
            SELECT id, encrypted_secret_payload
            FROM enterprise_credentials
            WHERE integration_type = 'github'
              AND scope_type = 'user'
              AND owner_user_id = $1::uuid
              AND status = 'active'
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            owner_user_id,
        )
        return dict(row) if row else None

    async def has_later_reusable_sandbox_task(
        self,
        *,
        request_id: str,
        task_id: str,
        sequence_order: int,
    ) -> bool:
        return bool(
            await self.conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM tasks
                    WHERE request_id = $1::uuid
                      AND id != $2::uuid
                      AND sequence_order > $3
                      AND status IN ('pending', 'planned', 'running', 'needs_review')
                      AND COALESCE(
                          (sandbox_config->>'reuse_within_request')::boolean,
                          false
                      )
                )
                """,
                request_id,
                task_id,
                sequence_order,
            )
        )

    async def count_owned_active_tasks(self, instance_id: str) -> int:
        count = await self.conn.fetchval(
            "SELECT COUNT(*) FROM tasks "
            "WHERE claimed_by = $1 AND status IN ('claimed', 'running')",
            instance_id,
        )
        return int(count or 0)

    async def try_reserve_idle_exit(
        self,
        organization_id: str,
        instance_id: str,
        min_warm: int,
        *,
        stale_seconds: int = 300,
    ) -> bool:
        """Whether an idle worker may leave without dropping below the warm floor.

        Serialized per organization with an advisory lock, so two idle workers
        cannot both read "there are two of us" and both leave. On approval the
        caller is marked ``stopping`` inside the same transaction, so the next
        worker's count already excludes it.

        Only dispatcher instances count as workers, so the controller — which
        registers for the org it supervises — never inflates the floor.
        """
        async with self.conn.transaction():
            await self.conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"worker-warm-floor:{organization_id}",
            )
            remaining = await self.conn.fetchval(
                """SELECT COUNT(*) FROM daemon_instances
                   WHERE organization_id = $1::uuid
                     AND status = 'active'
                     AND instance_id <> $2
                     AND 'dispatcher' = ANY(roles)
                     AND last_seen_at > NOW() - ($3::int * INTERVAL '1 second')""",
                organization_id,
                instance_id,
                int(stale_seconds),
            )
            if int(remaining or 0) < max(0, min_warm):
                return False
            await self.conn.execute(
                """UPDATE daemon_instances
                   SET status = 'stopping', updated_at = NOW()
                   WHERE organization_id = $1::uuid AND instance_id = $2""",
                organization_id,
                instance_id,
            )
            return True

    async def count_work_for_org(self, organization_id: str) -> dict[str, int]:
        """Count the work an organization actually has, for worker supervision.

        Counts only — never selects tenant content (no title, description, or
        result, and no joins beyond the request row the gate needs). The
        controller uses this to decide how many workers an org needs without
        learning what the work is.

        ``pending`` counts only *dispatchable* tasks, using the dispatcher's own
        predicate: raw ``pending`` rows include leftovers from cancelled requests
        and stage-gated tasks that will never be claimed, and spawning workers
        for those would churn containers forever.

        ``running`` counts claimed/running tasks and matters as much as
        ``pending``: when no worker is alive, a crashed worker's task sits
        ``claimed`` with an expired lease. Seeing it lets the controller spawn a
        worker, whose dispatch loop then releases the stale claim and retries.
        """
        from lucent.db.requests import (
            DISPATCHABLE_TASK_PREDICATE,
            DISPATCHABLE_TASKS_FROM,
        )

        pending = await self.conn.fetchval(
            f"SELECT COUNT(*) {DISPATCHABLE_TASKS_FROM} "
            f"WHERE {DISPATCHABLE_TASK_PREDICATE}",
            organization_id,
        )
        running = await self.conn.fetchval(
            "SELECT COUNT(*) FROM tasks "
            "WHERE organization_id = $1::uuid AND status IN ('claimed', 'running')",
            organization_id,
        )
        return {"pending": int(pending or 0), "running": int(running or 0)}

    async def listen_connection_alive(self) -> bool:
        return bool(await self.conn.fetchval("SELECT 1"))

    async def has_schedules(self) -> bool:
        return bool(
            await self.conn.fetchval("SELECT 1 FROM schedules LIMIT 1")
        )
