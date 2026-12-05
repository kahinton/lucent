"""Server-side built-in system schedule runner.

Runs critical maintenance schedules directly in the API process so they still
execute when the daemon is unavailable.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg

from lucent.db import get_pool
from lucent.db.memory import MemoryRepository
from lucent.db.pool import runner_guc_preamble, tenant_guc_scrub
from lucent.db.requests import RequestRepository
from lucent.db.schedules import ScheduleRepository
from lucent.logging import get_logger
from lucent.settings import daemon_vitality_scoring_minutes


def _system_guc_preamble() -> str:
    """Session-local GUC preamble binding app.role='system' (system-infra)."""
    return runner_guc_preamble()


def _system_guc_scrub() -> str:
    """Session-local scrub clearing tenant GUCs after a system-infra block."""
    return tenant_guc_scrub()

logger = get_logger("api.system_schedules")

STALE_TASK_REAPER_TITLE = "Stale Task Reaper"
STALE_TASK_REAPER_INTERVAL_SECONDS = int(
    os.environ.get("LUCENT_STALE_REAPER_INTERVAL_SECONDS", "120")
)

#: Grace period before an expired API key row is deleted. Recent lapses stay
#: visible for debugging; the historical backlog is what needs clearing.
API_KEY_PURGE_GRACE_DAYS = int(os.environ.get("LUCENT_API_KEY_PURGE_GRACE_DAYS", "30"))

#: How often the loop reaps expired keys. The table grows by tens of rows a
#: day, so hourly is plenty and keeps each run trivial.
API_KEY_PURGE_INTERVAL_SECONDS = int(
    os.environ.get("LUCENT_API_KEY_PURGE_INTERVAL_SECONDS", "3600")
)
STALE_TASK_REAPER_STALE_MINUTES = int(
    os.environ.get("LUCENT_STALE_HEARTBEAT_MINUTES", "30")
)
SYSTEM_SCHEDULE_CHECK_SECONDS = int(
    os.environ.get("LUCENT_SYSTEM_SCHEDULE_CHECK_SECONDS", "30")
)
SYSTEM_SCHEDULE_STARTUP_DELAY_SECONDS = int(
    os.environ.get("LUCENT_SYSTEM_SCHEDULE_STARTUP_DELAY_SECONDS", "15")
)
VITALITY_SCORING_INTERVAL_SECONDS = daemon_vitality_scoring_minutes() * 60
VITALITY_SCORING_BATCH_SIZE = int(
    os.environ.get("LUCENT_VITALITY_SCORING_BATCH_SIZE", "500")
)

STALE_TASK_REAPER_ACTION = {
    "action_type": "server_function",
    "title": "Release stale task claims",
    "description": (
        "Runs directly inside the Lucent API process. It releases task claims "
        "only when the claim lease expired, the owning daemon is dead, or the "
        "task shows no activity (heartbeat, tool audit, or task events) for the "
        "stale threshold. Actively working tasks are never released. Results "
        "are recorded in schedule_runs; no agent task is dispatched."
    ),
    "function": "release_stale_tasks",
    "module": "lucent.api.system_schedules",
    "execution_boundary": "api_process",
    "preflight": "stale_task_reaper_has_work",
    "sequence_order": 0,
}

_system_schedule_runner_task: asyncio.Task | None = None
_last_vitality_scoring_at_by_org: dict[str, datetime] = {}
_last_api_key_purge_at: datetime | None = None


async def ensure_server_system_schedules() -> int:
    """Ensure built-in server-side schedules exist for each organization.

    System-infra path: iterates ALL organizations by design (the org list
    itself is the workload). Each connection block binds the RLS
    ``app.role='system'`` session branch and scrubs it on release.
    """
    pool = await get_pool()
    if pool is None:
        return 0

    repo = ScheduleRepository(pool)
    created = 0
    rows = await repo.list_daemon_service_users()

    schedule_specs = [
        {
            "title": STALE_TASK_REAPER_TITLE,
            "description": (
                "Server-side stale-claim reaper. Releases expired task claims "
                "without depending on daemon availability. Short-circuits with "
                "schedule.skipped when there are no stale claims to release."
            ),
            "agent_type": "lucent",
            "interval_seconds": STALE_TASK_REAPER_INTERVAL_SECONDS,
            "preflight": "stale_task_reaper_has_work",
            "actions": [STALE_TASK_REAPER_ACTION],
            "review_instructions": (
                "No model review applies. Verify by checking schedule_runs.result "
                "and task claim state if this workflow reports released tasks."
            ),
        },
    ]

    for row in rows:
        # A system row without an owner cannot be triggered under the per-user
        # framework, so an org that has no active daemon-service identity is
        # skipped rather than given a permanently dormant reaper row.
        owner_id = row.get("daemon_user_id")
        if not owner_id:
            continue
        for spec in schedule_specs:
            try:
                existing = await repo.get_system_schedule_id(
                    spec["title"], row["organization_id"]
                )
                sched = await repo.ensure_system_schedule(
                    title=spec["title"],
                    org_id=row["organization_id"],
                    description=spec["description"],
                    agent_type=spec["agent_type"],
                    schedule_type="interval",
                    interval_seconds=spec["interval_seconds"],
                    prompt="",
                    trigger_config={
                        "schedule_type": "interval",
                        "interval_seconds": spec["interval_seconds"],
                        "timezone": "UTC",
                        "execution_mode": "server_side",
                        "runner": "api_process",
                        "preflight": spec["preflight"],
                    },
                    request_template={
                        "title_prefix": "[Server Workflow]",
                        "title": spec["title"],
                        "description": (
                            "Server-side maintenance workflow. No request is created; "
                            "results are recorded on schedule_runs."
                        ),
                    },
                    actions=spec["actions"],
                    review_instructions=spec["review_instructions"],
                    created_by=owner_id,
                    user_id=owner_id,
                )
            except asyncpg.ForeignKeyViolationError:
                # The organization was deleted between the org listing above and
                # this insert. Since hyperadmins can purge a tenant at any moment
                # while this runner loops every 30s, that is a normal race rather
                # than an error: skip the departed tenant and keep seeding the
                # rest. Without this, one deletion aborts the whole sweep and
                # leaves every other org without its system schedules.
                logger.info(
                    "Skipping system schedule seeding for deleted organization %s",
                    row["organization_id"],
                )
                break
            if not existing and sched:
                created += 1

    if created:
        logger.info("Seeded %d server system schedule(s)", created)
    return created


async def execute_stale_task_reaper_schedule(
    sched: dict[str, Any],
    *,
    force: bool = False,
    advance_schedule: bool = True,
) -> dict[str, Any] | None:
    """Execute one Stale Task Reaper workflow row.

    This is the server-function implementation behind the workflow action. It
    intentionally does not create a request or task; its durable artifact is the
    schedule run record.
    """
    pool = await get_pool()
    if pool is None:
        return None

    sched_repo = ScheduleRepository(pool)
    req_repo = RequestRepository(pool)
    schedule_id = str(sched["id"])
    org_id = str(sched["organization_id"])
    # Owner-scoped trigger (migration 177). A built-in workflow belongs to one
    # user; a row with no owner must not be fired org-wide. Skip it rather than
    # widening the trigger.
    owner = str(sched["user_id"]) if sched.get("user_id") else None
    if owner is None:
        # The system organization is excluded from the per-user backfill by
        # design: it holds instance secrets only, has no daemon-service identity
        # and therefore no possible owner. Its reaper row is expected to stay
        # ownerless — describing it as a pending backfill would be wrong.
        from lucent.builtin_definitions import SYSTEM_ORG_NAME
        from lucent.db.organization import OrganizationRepository

        org = await OrganizationRepository(pool).get_by_id(
            UUID(org_id)
        )
        if org and org.get("name") == SYSTEM_ORG_NAME:
            logger.debug(
                "Skipping system workflow %s in %s; the system organization is "
                "excluded from per-user ownership by design.",
                schedule_id,
                SYSTEM_ORG_NAME,
            )
            return {
                "schedule": sched,
                "skipped": True,
                "reason": "excluded_by_design",
            }
        logger.warning(
            "Skipping system workflow %s (no user_id); the row has no owner and "
            "cannot be triggered until it is assigned one.",
            schedule_id,
        )
        return {"schedule": sched, "skipped": True, "reason": "no_owner"}

    run = await sched_repo.mark_schedule_run(
        schedule_id,
        force=force,
        advance_schedule=advance_schedule,
        org_id=org_id,
        user_id=owner,
    )
    if not run:
        return {"schedule": sched, "already_fired": True}

    try:
        has_stale = await req_repo.stale_task_reaper_has_work(
            stale_minutes=STALE_TASK_REAPER_STALE_MINUTES,
            org_id=org_id,
        )
        has_orphans = await req_repo.has_orphaned_tasks(org_id=org_id)
        # Requests stranded in a status their tasks can no longer move are the
        # same class of drift as a stale claim, and this is the only server-side
        # sweep that runs on a timer — so it is where the reconciliation has to
        # happen. `RequestRepository.reconcile_request_statuses` is a no-op when
        # nothing is stuck, so the extra call costs one indexed query per pass.
        reconciled = await req_repo.reconcile_request_statuses(org_id=org_id)
        if not has_stale and not has_orphans and not reconciled:
            skip_event = {
                "event_type": "schedule.skipped",
                "schedule_id": schedule_id,
                "schedule_name": STALE_TASK_REAPER_TITLE,
                "reason": "no_stale_tasks",
                "candidate_count": 0,
            }
            await sched_repo.complete_run(
                str(run["id"]),
                result=json.dumps(skip_event),
                org_id=org_id,
                user_id=owner,
            )
            logger.info(json.dumps(skip_event, sort_keys=True))
            return {"schedule": sched, "run": run, "skipped": True, "event": skip_event}

        cancelled = await req_repo.cancel_orphaned_tasks(org_id=org_id)
        released = await req_repo.release_stale_tasks(
            stale_minutes=STALE_TASK_REAPER_STALE_MINUTES,
            org_id=org_id,
        )
        await sched_repo.complete_run(
            str(run["id"]),
            result=f"released={released} cancelled={cancelled} reconciled={reconciled}",
            org_id=org_id,
            user_id=owner,
        )
        if released:
            logger.info(
                "Server stale-task reaper released %d task(s) for org=%s",
                released,
                org_id[:8],
            )
        if cancelled:
            logger.info(
                "Server stale-task reaper cancelled %d orphaned task(s) for org=%s",
                cancelled,
                org_id[:8],
            )
        if reconciled:
            logger.info(
                "Server stale-task reaper reconciled %d request(s) for org=%s",
                reconciled,
                org_id[:8],
            )
        return {
            "schedule": sched,
            "run": run,
            "released": released,
            "cancelled": cancelled,
            "reconciled": reconciled,
        }
    except Exception as exc:
        await sched_repo.fail_run(
            str(run["id"]), error=str(exc)[:1000], org_id=org_id, user_id=owner
        )
        logger.exception("Server stale-task reaper failed for schedule %s", schedule_id)
        raise


async def run_vitality_scoring_background_once(*, force: bool = False) -> int:
    """Run deterministic vitality scoring for due organizations without a workflow row."""
    pool = await get_pool()
    if pool is None:
        return 0

    sched_repo = ScheduleRepository(pool)
    memory_repo = MemoryRepository(pool)
    now = datetime.now(UTC)
    executed = 0

    org_ids = await sched_repo.list_organization_ids()

    for org_id in org_ids:
        last_run_at = _last_vitality_scoring_at_by_org.get(org_id)
        if not force and last_run_at is not None:
            elapsed = (now - last_run_at).total_seconds()
            if elapsed < VITALITY_SCORING_INTERVAL_SECONDS:
                continue

        try:
            if not await sched_repo.memory_vitality_scoring_has_work(org_id):
                _last_vitality_scoring_at_by_org[org_id] = now
                continue

            score_result = await memory_repo.compute_vitality_scores(
                batch_size=VITALITY_SCORING_BATCH_SIZE,
                organization_id=org_id,
            )
            _last_vitality_scoring_at_by_org[org_id] = now
            executed += 1
            logger.info(
                json.dumps(
                    {
                        "event_type": "background.vitality_scoring.completed",
                        "organization_id": org_id,
                        "processed": score_result.get("processed", 0),
                        "updated": score_result.get("updated", 0),
                        "stage_transitions": score_result.get("stage_transitions", 0),
                        "computed_at": score_result.get("computed_at").isoformat()
                        if score_result.get("computed_at")
                        else None,
                    },
                    sort_keys=True,
                )
            )
        except Exception:
            logger.exception("Background vitality scoring failed for org=%s", org_id)

    return executed


async def reap_expired_api_keys_once() -> dict[str, Any]:
    """Delete API keys whose expiry has passed, keeping a grace window.

    Scoped keys for task agents are minted with a 60-minute TTL, and nothing
    used to reap them: expiry was only enforced at verification time, so the
    row stayed ``is_active = true`` forever. On this instance that accumulated
    22,435 permanently-dead rows, all counted as "active API keys".

    Deleting them is safe: an expired key cannot authenticate, and
    ``tool_call_audit_log.api_key_id`` is ``ON DELETE SET NULL`` so history is
    preserved (in practice no audit row referenced an expired key anyway).

    The grace window keeps a *recently* lapsed key visible when debugging;
    only keys expired longer ago than ``API_KEY_PURGE_GRACE_DAYS`` are removed.
    """
    pool = await get_pool()
    if pool is None:
        return {"deleted": 0, "candidates": 0}

    from lucent.db.api_key import ApiKeyRepository

    result = await ApiKeyRepository(pool).purge_expired(
        older_than_days=API_KEY_PURGE_GRACE_DAYS
    )
    if result.get("deleted"):
        logger.info(
            "Reaped %d expired API key(s) (grace %sd)",
            result["deleted"],
            API_KEY_PURGE_GRACE_DAYS,
        )
    return result


async def run_server_system_schedules_once() -> int:
    """Execute due server-side built-in schedules once."""
    pool = await get_pool()
    if pool is None:
        return 0

    sched_repo = ScheduleRepository(pool)

    due = await sched_repo.get_due_server_system_schedules()
    executed = 0

    for sched in due:
        if not sched.get("is_system"):
            continue
        if sched.get("title") != STALE_TASK_REAPER_TITLE:
            continue

        try:
            result = await execute_stale_task_reaper_schedule(sched)
        except Exception:
            logger.exception("Server stale-task reaper schedule failed: %s", sched.get("id"))
            executed += 1
            continue
        if result and result.get("already_fired"):
            continue
        executed += 1

    return executed


async def _maybe_reap_expired_api_keys() -> None:
    """Reap expired API keys at most once per interval. Never raises."""
    global _last_api_key_purge_at

    now = datetime.now(UTC)
    if (
        _last_api_key_purge_at is not None
        and (now - _last_api_key_purge_at).total_seconds() < API_KEY_PURGE_INTERVAL_SECONDS
    ):
        return

    _last_api_key_purge_at = now
    try:
        await reap_expired_api_keys_once()
    except Exception:  # noqa: BLE001 — housekeeping must not kill the loop
        logger.exception("Expired API key reap failed")


async def _server_system_schedule_loop() -> None:
    """Poll and execute due server-side built-in schedules."""
    from lucent.db.pool import clear_tenant_scope, set_tenant_scope

    await asyncio.sleep(SYSTEM_SCHEDULE_STARTUP_DELAY_SECONDS)
    logger.info(
        "Server system schedule runner started (check=%ss, reaper interval=%ss)",
        SYSTEM_SCHEDULE_CHECK_SECONDS,
        STALE_TASK_REAPER_INTERVAL_SECONDS,
    )

    while True:
        try:
            # System-infra scope for the due-schedule enumeration
            # (get_due_schedules has no per-org context). Bound inside the
            # loop task — this task was created from unbound context, so
            # the scope never leaks into request/daemon task handling.
            set_tenant_scope(role="system")
            try:
                await run_server_system_schedules_once()
                await _maybe_reap_expired_api_keys()
            finally:
                clear_tenant_scope()
            await run_vitality_scoring_background_once()
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Server system schedule loop error")
        await asyncio.sleep(SYSTEM_SCHEDULE_CHECK_SECONDS)


async def start_server_system_schedule_runner() -> None:
    """Seed schedules and start the server-side schedule runner."""
    global _system_schedule_runner_task

    await ensure_server_system_schedules()

    if _system_schedule_runner_task is None or _system_schedule_runner_task.done():
        _system_schedule_runner_task = asyncio.create_task(
            _server_system_schedule_loop(),
            name="server-system-schedule-runner",
        )


async def stop_server_system_schedule_runner() -> None:
    """Stop the server-side schedule runner."""
    global _system_schedule_runner_task

    if _system_schedule_runner_task and not _system_schedule_runner_task.done():
        _system_schedule_runner_task.cancel()
        try:
            await _system_schedule_runner_task
        except asyncio.CancelledError:
            pass
    _system_schedule_runner_task = None
