"""Per-user built-in workflows: the single canonical definition and its seeder.

Every human user owns exactly one copy of the built-in workflow set. A copy is
a ``schedules`` row (there is no separate ``workflows`` table) with:

* ``organization_id`` — the user's organization (tenant boundary),
* ``user_id``         — the owner (migration 177). Every workflow row belongs
  to exactly one user; there is no org-global or NULL-owner built-in.
* ``created_by``      — also the user, so attribution and the migration-123
  trigger produce the matching ``auth_clearances`` owner grant automatically.
* ``builtin_key``     — the durable built-in identity (added by migration 177).
* ``is_system`` = true — still a built-in (protected from ad-hoc deletion).

Schema contract
---------------
This module requires, from migration 177:

* nullable ``schedules.user_id UUID`` and ``schedules.builtin_key TEXT``
  columns, and
* the partial unique index ``uniq_schedules_builtin_per_user`` over
  ``(organization_id, COALESCE(user_id, zero), COALESCE(builtin_key, title))``
  ``WHERE is_system = true``.

The concurrency guarantee does not depend on knowing that constraint's name:
it is a transaction-scoped PostgreSQL advisory lock plus
``INSERT ... ON CONFLICT DO NOTHING``. There is deliberately no
check-then-insert race in application code — the database is the arbiter.

Idempotency
-----------
A second call for the same ``(organization_id, user_id)`` performs no INSERT
and no UPDATE, so every row and every timestamp (``created_at``,
``updated_at``, ``next_run_at``) stays byte-identical. Definition refreshes are
*not* performed here: a per-user copy is written once and owned by the user.

Canonical definitions
---------------------
The workflow prompts are not copied into this module. They are resolved at
seed time from their existing authoritative locations:

* ``daemon.prompts.system`` for the Learning Extraction, Experience
  Compression, and Shadow Forget Scoring prompts;
* ``daemon/prompts/cognitive.md`` plus :data:`COGNITIVE_CYCLE_INSTRUCTION` for
  Cognitive Planning.

Cadence values come from :mod:`lucent.settings`, the same source the daemon
uses. A prompt or cadence edit therefore flows to newly seeded users without a
second copy in this file that could silently diverge.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from lucent.db.pool import scoped_acquire, scoped_acquire_on
from lucent.logging import get_logger

logger = get_logger("builtin_workflows")

# Stable built-in identities. These are the durable keys recorded on every
# user's copy and must never change once rows exist.
BUILTIN_WORKFLOW_KEYS: tuple[str, ...] = (
    "cognitive_planning",
    "learning_extraction",
    "experience_compression",
    "shadow_forget_scoring",
)

# Appended to the raw cognitive.md prompt. Kept here so both the per-user
# seeder and the daemon's cognitive cycle render the exact same instruction
# from one definition.
COGNITIVE_CYCLE_INSTRUCTION = (
    "Begin your cognitive cycle. Load state with list_active_work() and "
    "list_pending_requests(). Search for active goal memories with "
    "search_memories(type='goal', limit=20) and create requests for any "
    "unaddressed active goals. Call list_available_models() before "
    "assigning models to tasks. Perceive, reason, decide. Use request/task "
    "tools to create work items. Output a brief summary of your decisions."
)


@dataclass(frozen=True)
class BuiltinWorkflowDefinition:
    """One built-in workflow and where its prompt text comes from."""

    key: str
    title: str
    description: str
    agent_type: str
    schedule_type: str
    interval_seconds: int | None = None
    cron_expression: str | None = None
    startup_offset_seconds: int = 0
    allow_concurrent: bool = False
    # Exactly one prompt source is set.
    prompt_attribute: str | None = None
    prompt_path: str | None = None


def _repo_root() -> Path:
    """Return the repository root for both source checkouts and containers."""
    return Path(__file__).resolve().parents[2]


def _resolve_repo_path(relative: str) -> Path:
    for candidate in (_repo_root() / relative, Path("/app") / relative):
        if candidate.is_file():
            return candidate
    return _repo_root() / relative


def build_cognitive_schedule_prompt(cognitive_prompt_path: Path | None = None) -> str:
    """Render the Cognitive Planning schedule prompt from its canonical file."""
    path = cognitive_prompt_path or _resolve_repo_path("daemon/prompts/cognitive.md")
    cognitive = path.read_text() if path.is_file() else ""
    return f"{cognitive}\n\n{COGNITIVE_CYCLE_INSTRUCTION}"


def _load_prompt(definition: BuiltinWorkflowDefinition) -> str:
    """Resolve a definition's prompt from its single authoritative source."""
    if definition.prompt_attribute:
        import importlib

        try:
            module = importlib.import_module("daemon.prompts.system")
        except Exception as exc:  # pragma: no cover - deployment wiring error
            raise RuntimeError(
                "Cannot seed built-in workflows: the canonical prompt module "
                "'daemon.prompts.system' is not importable. The daemon package "
                "ships alongside lucent; a missing module means the deployment "
                "is incomplete."
            ) from exc
        value = getattr(module, definition.prompt_attribute, None)
        if not isinstance(value, str):
            raise RuntimeError(
                "Cannot seed built-in workflows: canonical prompt "
                f"'daemon.prompts.system.{definition.prompt_attribute}' is "
                "missing. Refusing to seed a workflow with an empty prompt."
            )
        return value

    if definition.prompt_path:
        path = _resolve_repo_path(definition.prompt_path)
        if not path.is_file():
            raise RuntimeError(
                "Cannot seed built-in workflows: canonical prompt file "
                f"'{definition.prompt_path}' was not found under {_repo_root()}."
            )
        prompt = path.read_text()
        if definition.key == "cognitive_planning":
            return f"{prompt}\n\n{COGNITIVE_CYCLE_INSTRUCTION}"
        return prompt

    raise RuntimeError(
        f"Built-in workflow '{definition.key}' declares no prompt source."
    )


def builtin_workflow_definitions(
    organization_id: UUID | str,
) -> tuple[BuiltinWorkflowDefinition, ...]:
    """Return the built-in workflow set for one organization.

    Cadences are read from ``lucent.settings`` (per-org overridable), matching
    the daemon's cadence source, so an operator tuning an interval changes what
    new users are seeded with.
    """
    from lucent import settings

    org = str(organization_id)
    return (
        BuiltinWorkflowDefinition(
            key="cognitive_planning",
            title="Cognitive Planning",
            description=(
                "Autonomous planning cycle — perceive state, reason about "
                "priorities, create requests and tasks to drive work forward. "
                "Short-circuits with schedule.skipped when cheap state probes "
                "find no actionable planning signals."
            ),
            agent_type="lucent",
            schedule_type="interval",
            interval_seconds=settings.daemon_interval_minutes(
                organization_id=org
            )
            * 60,
            allow_concurrent=True,
            prompt_path="daemon/prompts/cognitive.md",
        ),
        BuiltinWorkflowDefinition(
            key="learning_extraction",
            title="Learning Extraction",
            description=(
                "Process recent work results and feedback into small, focused "
                "technical memories, or update the relevant skill, agent, or "
                "tool. Prefer several precise memories over one broad one: "
                "memories are retrieved by semantic similarity, so a narrow "
                "memory about one system retrieves better than a large merged "
                "one. Record durable facts only — never a report of the run "
                "itself. Short-circuits with schedule.skipped when there are "
                "no unextracted recent result or feedback memories."
            ),
            agent_type="reflection",
            schedule_type="interval",
            interval_seconds=settings.daemon_learning_minutes(
                organization_id=org
            )
            * 60,
            prompt_attribute="LEARNING_EXTRACTION_PROMPT",
        ),
        BuiltinWorkflowDefinition(
            key="experience_compression",
            title="Experience Compression",
            description=(
                "Daily compression of granular experience memories into "
                "concise daily digests. Short-circuits with schedule.skipped "
                "when there are no eligible experience memories before today."
            ),
            agent_type="memory",
            schedule_type="cron",
            cron_expression="0 4 * * *",
            prompt_attribute="EXPERIENCE_COMPRESSION_PROMPT",
        ),
        BuiltinWorkflowDefinition(
            key="shadow_forget_scoring",
            title="Shadow Forget Scoring",
            description=(
                "Run Candidate-A graph-centrality pruning as shadow-only "
                "scoring. Writes sidecar rows and emits comparison metrics "
                "only. Short-circuits with schedule.skipped when shadow "
                "forgetting is disabled or no memories need fresh sidecar "
                "scores."
            ),
            agent_type="memory",
            schedule_type="interval",
            interval_seconds=settings.daemon_shadow_forget_scoring_minutes(
                organization_id=org
            )
            * 60,
            startup_offset_seconds=settings.daemon_shadow_forget_offset_minutes(
                organization_id=org
            )
            * 60,
            prompt_attribute="SHADOW_FORGET_SCORING_PROMPT",
        ),
    )


_INSERT_SQL = """
    INSERT INTO schedules (
        title, organization_id, description, agent_type, schedule_type,
        interval_seconds, cron_expression, next_run_at, prompt,
        created_by, user_id, is_system, builtin_key, enabled, trigger_type,
        trigger_config, request_template, actions, review_instructions
    )
    VALUES (
        $1, $2::uuid, $3, $4, $5,
        $6, $7, $8, $9,
        $10::uuid, $11::uuid, true, $12, true, 'schedule',
        ($13::text)::jsonb, ($14::text)::jsonb, ($15::text)::jsonb, $16
    )
    ON CONFLICT DO NOTHING
    RETURNING id
"""


def _row_values(
    definition: BuiltinWorkflowDefinition,
    organization_id: str,
    user_id: str,
    now: datetime,
) -> tuple[Any, ...]:
    prompt = _load_prompt(definition)

    trigger_config: dict[str, Any] = {
        "schedule_type": definition.schedule_type,
        "timezone": "UTC",
    }
    if definition.interval_seconds is not None:
        trigger_config["interval_seconds"] = definition.interval_seconds
    if definition.cron_expression is not None:
        trigger_config["cron_expression"] = definition.cron_expression
    if definition.allow_concurrent:
        trigger_config["allow_concurrent"] = True

    request_template = {
        "title_prefix": "[Scheduled]",
        "title": definition.title,
        "description": definition.description,
        "dependency_policy": "strict",
    }
    actions = [
        {
            "action_type": "task",
            "title": definition.title,
            "description": prompt,
            "agent_type": definition.agent_type,
            "sequence_order": 0,
        }
    ]

    if definition.schedule_type == "interval" and definition.interval_seconds:
        next_run_at = now + timedelta(
            seconds=definition.interval_seconds + definition.startup_offset_seconds
        )
    else:
        next_run_at = now + timedelta(minutes=5)

    return (
        definition.title,
        organization_id,
        definition.description,
        definition.agent_type,
        definition.schedule_type,
        definition.interval_seconds,
        definition.cron_expression,
        next_run_at,
        prompt,
        user_id,
        user_id,
        definition.key,
        json.dumps(trigger_config),
        json.dumps(request_template),
        json.dumps(actions),
        "Review the generated request and recorded task outputs before approval.",
    )


async def _insert_builtin_workflow_row(conn: Any, values: tuple[Any, ...]) -> Any:
    """Insert one copy; return its id, or None if the constraint won the race.

    Split out as a module-level function so the failure-injection test can
    replace it without touching transaction or locking logic.
    """
    row = await conn.fetchrow(_INSERT_SQL, *values)
    return row["id"] if row is not None else None


async def _seed_on_connection(
    conn: Any,
    organization_id: UUID | str,
    user_id: UUID | str,
) -> dict[str, int]:
    """Seed one user's copies using an existing, already-transacted connection."""
    org = str(organization_id)
    uid = str(user_id)

    # Transaction-scoped advisory lock keyed on the tenant+user pair. Concurrent
    # calls for the same user serialise here; the lock releases with the
    # transaction, including on error. ON CONFLICT DO NOTHING is the second,
    # constraint-backed layer for any writer that bypasses this lock.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"builtin_workflows:{org}:{uid}",
    )

    definitions = builtin_workflow_definitions(org)
    keys = [d.key for d in definitions]

    existing_rows = await conn.fetch(
        """
        SELECT builtin_key
        FROM schedules
        WHERE organization_id = $1::uuid
          AND user_id = $2::uuid
          AND is_system = true
          AND builtin_key = ANY($3::text[])
        """,
        org,
        uid,
        keys,
    )
    present = {row["builtin_key"] for row in existing_rows}

    # A timestamp is only ever minted for a row that is actually inserted. A
    # no-op repeat call therefore leaves created_at/updated_at/next_run_at
    # exactly as they were.
    now = datetime.now(timezone.utc)
    created = 0
    for definition in definitions:
        if definition.key in present:
            continue
        inserted_id = await _insert_builtin_workflow_row(
            conn, _row_values(definition, org, uid, now)
        )
        if inserted_id is not None:
            created += 1

    existing = len(definitions) - created
    if created:
        logger.info(
            "Seeded %d built-in workflow(s) for user %s in org %s",
            created,
            uid,
            org,
        )
    return {"created": created, "existing": existing, "total": len(definitions)}


async def ensure_builtin_workflows(
    organization_id: UUID | str,
    user_id: UUID | str,
    *,
    pool: Any | None = None,
    conn: Any | None = None,
) -> dict[str, int]:
    """Guarantee a user owns exactly one copy of every built-in workflow.

    Idempotent and concurrency-safe. The whole seed runs in one transaction:

    * ``conn`` — seed on the caller's connection, inside the caller's existing
      transaction. The caller MUST already have a transaction open (as
      ``UserRepository.create`` does); this function does not open one, so the
      advisory lock and the inserts share that transaction's atomicity. User
      creation uses this so a seeding failure rolls the user row back too: a
      user is never left half-created and silently unseeded.
    * ``pool`` — seed in a fresh transaction on an explicit pool (tests).
    * neither — seed in a fresh transaction on the process pool.

    Returns ``{"created": n, "existing": m, "total": n + m}``.
    """
    if not organization_id or not user_id:
        raise ValueError(
            "ensure_builtin_workflows() requires both organization_id and "
            "user_id; refusing to seed an unscoped built-in workflow."
        )

    if conn is not None:
        return await _seed_on_connection(conn, organization_id, user_id)

    if pool is not None:
        async with scoped_acquire_on(
            pool,
            user_id=user_id,
            organization_id=organization_id,
        ) as acquired:
            async with acquired.transaction():
                return await _seed_on_connection(
                    acquired, organization_id, user_id
                )

    async with scoped_acquire(
        user_id=user_id,
        organization_id=organization_id,
    ) as acquired:
        async with acquired.transaction():
            return await _seed_on_connection(acquired, organization_id, user_id)


async def ensure_builtin_workflows_for_org(
    organization_id: UUID | str,
    *,
    pool: Any | None = None,
) -> dict[str, int]:
    """Seed every active human user in an organization.

    Provided for the backfill task so it reuses this service instead of writing
    a second implementation. Skips every daemon identity — the
    ``daemon-service:*`` account and any other ``role='daemon'`` user such as a
    remote-engine agent — because a daemon is infrastructure rather than a
    person and must not collect a human's per-user built-in copies.
    """
    org = str(organization_id)
    if pool is None:
        async with scoped_acquire(
            organization_id=org, role="system"
        ) as conn:
            user_ids = await _active_human_user_ids(conn, org)
    else:
        async with scoped_acquire_on(
            pool, organization_id=org, role="system"
        ) as conn:
            user_ids = await _active_human_user_ids(conn, org)

    totals = {"created": 0, "existing": 0, "users": 0}
    for user_id in user_ids:
        result = await ensure_builtin_workflows(
            org, user_id, pool=pool
        )
        totals["created"] += result["created"]
        totals["existing"] += result["existing"]
        totals["users"] += 1
    return totals


async def _active_human_user_ids(conn: Any, organization_id: str) -> list[str]:
    # A daemon identity is never a human owner: the role excludes every daemon
    # account (including remote-engine identities such as
    # ``remote-agent+<target>@lucent.local``), and the external_id prefix keeps
    # older ``daemon-service:*`` rows out even if their role ever drifts.
    rows = await conn.fetch(
        """
        SELECT id
        FROM users
        WHERE organization_id = $1::uuid
          AND is_active = true
          AND role <> 'daemon'
          AND COALESCE(external_id, '') NOT LIKE 'daemon-service:%'
        ORDER BY created_at
        """,
        organization_id,
    )
    return [str(row["id"]) for row in rows]
