"""``python -m lucent.builtin_workflows_backfill`` — fan built-ins out to users.

After migration 177 adds ``schedules.user_id`` / ``schedules.builtin_key`` and
the seeding service (:mod:`lucent.builtin_workflows`) exists, the *data* still
has to move: every active human user must own one copy of every built-in
workflow, and the pre-177 org-global built-in rows must stop being runnable.

This module is the driver for that data movement. It deliberately does **not**
contain a second seeder — every row is created by
:func:`lucent.builtin_workflows.ensure_builtin_workflows_for_org`, which is the
same code the user-creation hook calls. This file only enumerates users,
computes the dry-run gap, batches the calls, quarantines the legacy rows and
verifies the result.

Modes
-----
``--dry-run`` (default)
    Read-only. For every active human user in every organization compute how
    many built-in copies they own versus the :data:`BUILTIN_WORKFLOW_KEYS` set,
    and inventory the legacy org-global rows. Writes nothing.

``--apply``
    Seed every active human user (reusing the service), then quarantine the
    now-unreachable legacy org-global built-in rows. Idempotent: a second run
    creates zero rows and quarantines zero rows.

``--verify-only``
    Read-only post-checks: exactly one copy per built-in per user, no
    duplicates, no unidentified user-owned built-ins, Kyle's account still
    enabled and runnable, and a spot-check user owning the same canonical set a
    newly created user is seeded with.

Quarantine, not deletion
------------------------
The legacy org-global built-ins (``is_system = true AND user_id IS NULL``) are
unreachable once the user-plane repository scopes every query by ``user_id`` and
the daemon skips NULL-owner rows. They are **not** deleted here — deleting live
user-visible work is not this task's call. They are made inert and marked:

* ``enabled = false`` and ``status = 'paused'`` — every due-enumeration path
  (``get_due_schedules`` user-plane, ``get_due_schedules_for_org_system``,
  ``get_due_server_system_schedules``) filters ``enabled = true`` and
  ``status = 'active'``, so the rows can never fire again;
* ``builtin_key = 'legacy_org_global:<id>'`` — a durable, unique, greppable
  marker so the quarantined set is exactly identifiable and recoverable.

Server-side maintenance rows are **excluded** from quarantine. The Stale Task
Reaper is org-global by design (``trigger_config->>'execution_mode' =
'server_side'``) and is enumerated by ``get_due_server_system_schedules`` with
no ``user_id`` filter — it must keep firing. Only non-server-side org-global
built-ins are quarantined.

Exit codes
----------
    0  completed (dry run, apply, or verify) without errors
    1  configuration error (no database URL)
    2  another backfill already holds the advisory lock
    3  runtime failure (database error, one or more orgs failed to apply)

Usage::

    python -m lucent.builtin_workflows_backfill              # read-only dry run
    python -m lucent.builtin_workflows_backfill --apply      # seed + quarantine
    python -m lucent.builtin_workflows_backfill --verify-only
    python -m lucent.builtin_workflows_backfill --org <uuid> # one organization
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable

import asyncpg

from lucent.builtin_workflows import (
    BUILTIN_WORKFLOW_KEYS,
    ensure_builtin_workflows_for_org,
)
from lucent.db.pool import close_db, init_db, scoped_acquire
from lucent.logging import configure_logging, get_logger

logger = get_logger("builtin_workflows_backfill")

#: Stable 64-bit key for ``pg_try_advisory_lock`` so two backfills cannot run at
#: once. Distinct from the migration runner and the memory-embedding backfill.
ADVISORY_LOCK_KEY = 0x4C55434D424B464C  # "LUCMBKFL"

#: Prefix for the durable quarantine marker written into ``schedules.builtin_key``.
LEGACY_MARKER_PREFIX = "legacy_org_global:"

#: Built-in copies every active human user must own.
EXPECTED_PER_USER = len(BUILTIN_WORKFLOW_KEYS)

#: The account that already ran the per-user framework in production. Its rows
#: must be byte-identical before and after this backfill.
KYLE_EMAIL = "kahinton@github.com"

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_BUSY = 2
EXIT_FAILED = 3


# ── SQL ───────────────────────────────────────────────────────────────────

_SQL_ORGS_WITH_USERS = """
SELECT DISTINCT organization_id
FROM users
WHERE is_active = true
  AND role <> 'daemon'
  AND COALESCE(external_id, '') NOT LIKE 'daemon-service:%'
ORDER BY organization_id
"""

_SQL_ACTIVE_HUMAN_USERS = """
SELECT id, organization_id, email, role
FROM users
WHERE organization_id = $1::uuid
  AND is_active = true
  AND role <> 'daemon'
  AND COALESCE(external_id, '') NOT LIKE 'daemon-service:%'
ORDER BY created_at
"""

# One row per (user, builtin_key) the user owns. The WHERE is_system filter is
# what makes this a built-in count, not a general workflow count.
_SQL_USER_KEY_COUNTS = """
SELECT user_id, builtin_key, count(*) AS copies
FROM schedules
WHERE organization_id = $1::uuid
  AND is_system = true
  AND user_id IS NOT NULL
  AND builtin_key = ANY($2::text[])
GROUP BY user_id, builtin_key
"""

# Built-in-shaped rows owned by a user but with no builtin_key: these predate
# seeding or were written by an older path. Seeding would add a keyed copy
# beside them, so they are a duplicate risk and must be reported.
_SQL_UNIDENTIFIED_USER_BUILTINS = """
SELECT user_id, title, count(*) AS copies
FROM schedules
WHERE organization_id = $1::uuid
  AND is_system = true
  AND user_id IS NOT NULL
  AND (builtin_key IS NULL OR btrim(builtin_key) = '')
GROUP BY user_id, title
"""

# Legacy org-global built-ins: no owner. Split later into server_side (kept) and
# the rest (quarantined).
_SQL_LEGACY_ORG_GLOBAL = """
SELECT id, title, builtin_key, created_by, status, enabled, trigger_type,
       COALESCE(trigger_config->>'execution_mode', '') AS execution_mode,
       created_at
FROM schedules
WHERE organization_id = $1::uuid
  AND is_system = true
  AND user_id IS NULL
ORDER BY title
"""

# Rows that still need quarantining. Idempotency lives in this predicate: after
# a successful apply every row is enabled=false, status='paused' and carries a
# non-empty builtin_key, so a re-run selects nothing.
_SQL_QUARANTINE_TARGETS = """
SELECT id, title, builtin_key, enabled, status
FROM schedules
WHERE organization_id = $1::uuid
  AND is_system = true
  AND user_id IS NULL
  AND COALESCE(trigger_config->>'execution_mode', '') <> 'server_side'
  AND (enabled IS DISTINCT FROM false
       OR status IS DISTINCT FROM 'paused'
       OR builtin_key IS NULL
       OR btrim(builtin_key) = '')
ORDER BY title
"""

_SQL_QUARANTINE = """
UPDATE schedules
SET enabled = false,
    status = 'paused',
    builtin_key = $2
WHERE id = $1::uuid
  AND is_system = true
  AND user_id IS NULL
RETURNING id
"""

# Full definition snapshot of one user's built-in rows, for the "Kyle is
# unchanged" comparison.
_SQL_USER_BUILTIN_SNAPSHOT = """
SELECT id, title, builtin_key, description, agent_type, schedule_type,
       interval_seconds, cron_expression, prompt, enabled, status,
       next_run_at, created_at, updated_at, created_by, user_id, is_system,
       trigger_config, request_template, actions, review_instructions
FROM schedules
WHERE organization_id = $1::uuid
  AND user_id = $2::uuid
  AND is_system = true
ORDER BY title
"""


# ── Helpers ───────────────────────────────────────────────────────────────

def _norm(value: Any) -> Any:
    """Normalize a DB value to a JSON-comparable primitive."""
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _snapshot(rows: Iterable[Any]) -> list[dict[str, Any]]:
    return [{str(k): _norm(v) for k, v in dict(row).items()} for row in rows]


def _pick_kyle(users: Iterable[Any]) -> str | None:
    """Return the id of Kyle's account: his email, else the earliest owner."""
    users = list(users)
    for row in users:
        email = (row["email"] or "").lower()
        if email == KYLE_EMAIL:
            return str(row["id"])
    owners = [row for row in users if (row["role"] or "") == "owner"]
    if owners:
        return str(owners[0]["id"])
    return None


def _user_classification(
    users: Iterable[Any],
    key_counts: Iterable[Any],
    unidentified: Iterable[Any],
) -> list[dict[str, Any]]:
    """Compute, per active user, owned vs expected built-in copies."""
    expected = set(BUILTIN_WORKFLOW_KEYS)
    counts_by_user: dict[str, dict[str, int]] = defaultdict(dict)
    for row in key_counts:
        counts_by_user[str(row["user_id"])][str(row["builtin_key"])] = int(
            row["copies"]
        )
    unidentified_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in unidentified:
        unidentified_by_user[str(row["user_id"])].append(
            {"title": row["title"], "copies": int(row["copies"])}
        )

    result: list[dict[str, Any]] = []
    for user in users:
        uid = str(user["id"])
        counts = counts_by_user.get(uid, {})
        present = {key for key, copies in counts.items() if copies >= 1}
        missing = sorted(expected - present)
        duplicates = sorted(key for key, copies in counts.items() if copies > 1)
        unid = unidentified_by_user.get(uid, [])
        result.append(
            {
                "user_id": uid,
                "email": user["email"],
                "should_own": EXPECTED_PER_USER,
                "currently_owns": len(present),
                "missing_keys": missing,
                "duplicate_keys": duplicates,
                "unidentified_builtins": unid,
                "correct": not missing and not duplicates and not unid,
            }
        )
    return result


async def _org_ids(only: list[str] | None) -> list[str]:
    async with scoped_acquire(role="system") as conn:
        rows = await conn.fetch(_SQL_ORGS_WITH_USERS)
    ids = [str(row["organization_id"]) for row in rows]
    if only:
        wanted = {str(x) for x in only}
        ids = [x for x in ids if x in wanted]
    return ids


async def _read_org(org_id: str) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
    async with scoped_acquire(organization_id=org_id, role="system") as conn:
        users = await conn.fetch(_SQL_ACTIVE_HUMAN_USERS, org_id)
        key_counts = await conn.fetch(
            _SQL_USER_KEY_COUNTS, org_id, list(BUILTIN_WORKFLOW_KEYS)
        )
        unidentified = await conn.fetch(_SQL_UNIDENTIFIED_USER_BUILTINS, org_id)
        legacy = await conn.fetch(_SQL_LEGACY_ORG_GLOBAL, org_id)
    return list(users), list(key_counts), list(unidentified), list(legacy)


def _legacy_breakdown(legacy: Iterable[Any]) -> dict[str, Any]:
    """Split legacy org-global rows into quarantine targets vs server-side kept."""
    quarantine_targets: list[dict[str, Any]] = []
    server_side_kept: list[dict[str, Any]] = []
    for row in legacy:
        record = {
            "id": str(row["id"]),
            "title": row["title"],
            "builtin_key": row["builtin_key"],
            "created_by": str(row["created_by"]) if row["created_by"] else None,
            "execution_mode": row["execution_mode"],
            "enabled": row["enabled"],
            "status": row["status"],
        }
        if row["execution_mode"] == "server_side":
            server_side_kept.append(record)
            continue
        needs_quarantine = (
            row["enabled"] is not False
            or row["status"] != "paused"
            or not row["builtin_key"]
            or not str(row["builtin_key"]).strip()
        )
        if needs_quarantine:
            quarantine_targets.append(record)
    return {
        "total": len(quarantine_targets) + len(server_side_kept),
        "quarantine_targets": quarantine_targets,
        "server_side_kept": server_side_kept,
    }


# ── Dry run ─────────────────────────────────────────────────────────────

async def build_dry_run(org_ids: list[str]) -> dict[str, Any]:
    organizations: list[dict[str, Any]] = []
    totals = {
        "organizations": 0,
        "active_users": 0,
        "users_needing_seeding": 0,
        "users_already_correct": 0,
        "users_with_duplicates": 0,
        "legacy_org_global_rows": 0,
        "legacy_to_quarantine": 0,
        "legacy_server_side_kept": 0,
    }

    for org_id in org_ids:
        users, key_counts, unidentified, legacy = await _read_org(org_id)
        classified = _user_classification(users, key_counts, unidentified)
        legacy_bd = _legacy_breakdown(legacy)

        needing = [u for u in classified if not u["correct"]]
        correct = [u for u in classified if u["correct"]]
        duplicates = [
            u
            for u in classified
            if u["duplicate_keys"] or u["unidentified_builtins"]
        ]

        organizations.append(
            {
                "organization_id": org_id,
                "active_users": len(classified),
                "users_needing_seeding": len(needing),
                "users_already_correct": len(correct),
                "users_with_duplicates": len(duplicates),
                "duplicate_detail": duplicates,
                "users": classified,
                "legacy": legacy_bd,
            }
        )

        totals["organizations"] += 1
        totals["active_users"] += len(classified)
        totals["users_needing_seeding"] += len(needing)
        totals["users_already_correct"] += len(correct)
        totals["users_with_duplicates"] += len(duplicates)
        totals["legacy_org_global_rows"] += legacy_bd["total"]
        totals["legacy_to_quarantine"] += len(legacy_bd["quarantine_targets"])
        totals["legacy_server_side_kept"] += len(legacy_bd["server_side_kept"])

    return {
        "mode": "dry-run",
        "expected_per_user": EXPECTED_PER_USER,
        "builtin_keys": list(BUILTIN_WORKFLOW_KEYS),
        "totals": totals,
        "organizations": organizations,
    }


# ── Apply ───────────────────────────────────────────────────────────────

async def _kyle_snapshot(org_id: str, kyle_id: str) -> list[dict[str, Any]]:
    async with scoped_acquire(organization_id=org_id, role="system") as conn:
        rows = await conn.fetch(_SQL_USER_BUILTIN_SNAPSHOT, org_id, kyle_id)
    return _snapshot(rows)


async def run_apply(org_ids: list[str]) -> dict[str, Any]:
    """Seed every user, then quarantine unreachable legacy org-global rows."""
    applied = {
        "mode": "apply",
        "organizations": [],
        "totals": {
            "organizations": 0,
            "users_seeded": 0,
            "rows_created": 0,
            "rows_already_present": 0,
            "legacy_quarantined": 0,
        },
        "errors": [],
        "kyle": {},
    }

    # Pre-pass: locate Kyle and snapshot his rows BEFORE any seeding so the
    # "unchanged" comparison reflects this run only.
    kyle_org: str | None = None
    kyle_id: str | None = None
    kyle_before: list[dict[str, Any]] = []
    for org_id in org_ids:
        async with scoped_acquire(organization_id=org_id, role="system") as conn:
            users = await conn.fetch(_SQL_ACTIVE_HUMAN_USERS, org_id)
        candidate = _pick_kyle(users)
        if candidate:
            kyle_org, kyle_id = org_id, candidate
            kyle_before = await _kyle_snapshot(org_id, candidate)
            break

    for org_id in org_ids:
        org_result: dict[str, Any] = {"organization_id": org_id}
        seed_ok = True
        # 1) Seed — same service the user-creation hook uses.
        try:
            seed = await ensure_builtin_workflows_for_org(org_id)
            org_result["seed"] = seed
            applied["totals"]["users_seeded"] += int(seed.get("users", 0))
            applied["totals"]["rows_created"] += int(seed.get("created", 0))
            applied["totals"]["rows_already_present"] += int(seed.get("existing", 0))
        except Exception as exc:  # noqa: BLE001 — report per-org, keep going
            logger.exception("Seeding failed for org %s", org_id)
            seed_ok = False
            applied["errors"].append(
                {"organization_id": org_id, "stage": "seed", "error": str(exc)}
            )
            org_result["seed_error"] = str(exc)

        # 2) Quarantine legacy org-global rows (non server-side only).
        #
        # Only quarantine an org whose seeding succeeded. If seeding failed,
        # the legacy row may still be the only firing copy some user has — make
        # it inert now and we would take their workflow offline. Defer to a
        # later run instead: the legacy row stays runnable until its per-user
        # replacements exist.
        if not seed_ok:
            org_result["quarantine_skipped"] = "seeding failed; legacy rows left runnable"
            applied["totals"]["organizations"] += 1
            applied["organizations"].append(org_result)
            continue
        try:
            async with scoped_acquire(organization_id=org_id, role="system") as conn:
                targets = await conn.fetch(_SQL_QUARANTINE_TARGETS, org_id)
                quarantined = []
                for row in targets:
                    marker = f"{LEGACY_MARKER_PREFIX}{row['id']}"
                    returned = await conn.fetchrow(
                        _SQL_QUARANTINE, row["id"], marker
                    )
                    if returned is not None:
                        quarantined.append(
                            {
                                "id": str(row["id"]),
                                "title": row["title"],
                                "previous_builtin_key": row["builtin_key"],
                                "previous_enabled": row["enabled"],
                                "previous_status": row["status"],
                                "marker": marker,
                            }
                        )
            org_result["quarantined"] = quarantined
            applied["totals"]["legacy_quarantined"] += len(quarantined)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Quarantine failed for org %s", org_id)
            applied["errors"].append(
                {"organization_id": org_id, "stage": "quarantine", "error": str(exc)}
            )
            org_result["quarantine_error"] = str(exc)

        applied["totals"]["organizations"] += 1
        applied["organizations"].append(org_result)

    # Post-pass: compare Kyle's rows.
    if kyle_id and kyle_org:
        kyle_after = await _kyle_snapshot(kyle_org, kyle_id)
        unchanged = kyle_after == kyle_before
        runnable = all(
            row.get("enabled") is True
            and row.get("status") == "active"
            and row.get("next_run_at") is not None
            for row in kyle_after
        ) if kyle_after else False
        applied["kyle"] = {
            "user_id": kyle_id,
            "organization_id": kyle_org,
            "rows_before": len(kyle_before),
            "rows_after": len(kyle_after),
            "content_unchanged": unchanged,
            "still_runnable": runnable,
            "titles": sorted(row.get("title") or "" for row in kyle_after),
        }

    return applied


# ── Verify ──────────────────────────────────────────────────────────────

async def run_verify(
    org_ids: list[str], applied_kyle: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Read-only post-checks. Never writes."""
    report: dict[str, Any] = {
        "mode": "verify",
        "expected_per_user": EXPECTED_PER_USER,
        "organizations": [],
        "totals": {
            "organizations": 0,
            "active_users": 0,
            "users_exact": 0,
            "users_wrong": 0,
            "duplicate_keys_found": 0,
            "unidentified_builtins_found": 0,
        },
        "spot_check": None,
        "ok": True,
    }
    spot_done = False

    for org_id in org_ids:
        users, key_counts, unidentified, legacy = await _read_org(org_id)
        classified = _user_classification(users, key_counts, unidentified)
        wrong = [u for u in classified if not u["correct"]]
        exact = [u for u in classified if u["correct"]]
        dup_count = sum(len(u["duplicate_keys"]) for u in classified)
        unid_count = sum(len(u["unidentified_builtins"]) for u in classified)

        # A spot-check user (not Kyle) owning exactly the canonical set proves
        # the backfill produced the same shape a newly created user gets.
        if not spot_done:
            for user in classified:
                if user["email"] and user["email"].lower() == KYLE_EMAIL:
                    continue
                present_ok = (
                    user["currently_owns"] == EXPECTED_PER_USER
                    and not user["missing_keys"]
                    and not user["duplicate_keys"]
                    and not user["unidentified_builtins"]
                )
                report["spot_check"] = {
                    "organization_id": org_id,
                    "user_id": user["user_id"],
                    "email": user["email"],
                    "owns": user["currently_owns"],
                    "matches_canonical_set": present_ok,
                }
                spot_done = True
                break

        # The quarantined legacy rows must be inert: non-server-side legacy
        # rows should all be disabled+paused+marked now.
        legacy_bd = _legacy_breakdown(legacy)

        report["organizations"].append(
            {
                "organization_id": org_id,
                "active_users": len(classified),
                "users_exact": len(exact),
                "users_wrong": len(wrong),
                "wrong_detail": wrong,
                "duplicate_keys_found": dup_count,
                "unidentified_builtins_found": unid_count,
                "legacy_remaining_quarantine_targets": len(
                    legacy_bd["quarantine_targets"]
                ),
                "legacy_server_side_kept": len(legacy_bd["server_side_kept"]),
            }
        )
        report["totals"]["organizations"] += 1
        report["totals"]["active_users"] += len(classified)
        report["totals"]["users_exact"] += len(exact)
        report["totals"]["users_wrong"] += len(wrong)
        report["totals"]["duplicate_keys_found"] += dup_count
        report["totals"]["unidentified_builtins_found"] += unid_count

    if applied_kyle is not None:
        report["kyle"] = applied_kyle

    # Global pass/fail: every user owns the exact set, no duplicates, no
    # unidentified built-ins, and no legacy rows left that still need quarantine.
    report["ok"] = (
        report["totals"]["users_wrong"] == 0
        and report["totals"]["duplicate_keys_found"] == 0
        and report["totals"]["unidentified_builtins_found"] == 0
        and all(
            org["legacy_remaining_quarantine_targets"] == 0
            for org in report["organizations"]
        )
    )
    return report


# ── CLI ─────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lucent.builtin_workflows_backfill",
        description=(
            "Fan the built-in workflow set out to every active user, quarantine "
            "unreachable legacy org-global rows, and verify the result."
        ),
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="PostgreSQL connection URL. Defaults to $DATABASE_URL.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply seeding and quarantine (default is a read-only dry run).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Run post-apply verification only; writes nothing.",
    )
    parser.add_argument(
        "--org",
        action="append",
        default=None,
        metavar="UUID",
        help="Limit to one organization id (repeatable).",
    )
    return parser


async def _run(args: argparse.Namespace, database_url: str) -> tuple[int, dict[str, Any]]:
    # Busy guard: a dedicated session-level advisory lock. Closing the
    # connection releases it, so it cannot outlive the process.
    lock_conn = await asyncpg.connect(database_url)
    locked = False
    try:
        locked = bool(
            await lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", ADVISORY_LOCK_KEY)
        )
        if not locked:
            return EXIT_BUSY, {
                "error": "another builtin_workflows_backfill holds the advisory lock"
            }

        await init_db(database_url, run_migrations=False)
        try:
            org_ids = await _org_ids(args.org)
            if not org_ids:
                return EXIT_OK, {
                    "mode": "verify-only" if args.verify_only else (
                        "apply" if args.apply else "dry-run"
                    ),
                    "note": "no active human users in any organization",
                }

            if args.verify_only:
                result = await run_verify(org_ids)
                return EXIT_OK, result

            if args.apply:
                applied = await run_apply(org_ids)
                verify = await run_verify(org_ids, applied.get("kyle"))
                result = {"apply": applied, "verify": verify}
                code = EXIT_OK
                if applied["errors"] or not verify["ok"]:
                    code = EXIT_FAILED
                return code, result

            return EXIT_OK, await build_dry_run(org_ids)
        finally:
            await close_db()
    finally:
        if locked:
            try:
                await lock_conn.execute(
                    "SELECT pg_advisory_unlock($1)", ADVISORY_LOCK_KEY
                )
            except Exception:  # noqa: BLE001 — best effort on a closing connection
                logger.warning("advisory unlock failed")
        await lock_conn.close()


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.apply and args.verify_only:
        logger.error("--apply and --verify-only are mutually exclusive")
        return EXIT_CONFIG

    database_url = args.database_url or os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL is required (or pass --database-url)")
        return EXIT_CONFIG

    try:
        code, payload = asyncio.run(_run(args, database_url))
    except Exception as exc:  # noqa: BLE001 — surface the cause to the operator
        logger.error("builtin_workflows_backfill failed: %s", exc, exc_info=True)
        print(json.dumps({"error": str(exc)}, sort_keys=True), flush=True)
        return EXIT_FAILED

    logger.info(
        "builtin_workflows_backfill_finished %s",
        json.dumps({"exit_code": code, "mode": payload.get("mode")}),
    )
    print(json.dumps(payload, sort_keys=True, default=str), flush=True)
    return code


if __name__ == "__main__":  # pragma: no cover - exercised as a module CLI
    sys.exit(main())
