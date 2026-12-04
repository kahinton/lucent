-- Migration 177: Per-user ownership for built-in workflows.
--
-- Background
-- ----------
-- Workflows are `schedules` rows (082 evolved the table into the workflow
-- model); the built-in marker has been `schedules.is_system` since 049. Until
-- now a built-in workflow existed *once per organization* (or once globally, in
-- the daemon's bound service org) and per-user behaviour was a runtime fan-out
-- in the daemon. That is the legacy path this request removes.
--
-- The end state is one owner per workflow row:
--
--   * every workflow row belongs to exactly one user in exactly one
--     organization,
--   * being built-in is a durable attribute of the row (`is_system`, plus the
--     new `builtin_key` identity), not a property of a shared/global row, and
--   * there is no supported org-global or NULL-user variant of a built-in
--     workflow.
--
-- This migration adds the storage half. It deliberately does NOT fan the
-- existing org-global built-ins out to per-user copies — that is data movement
-- with a per-user blast radius and belongs to the dedicated backfill task, not
-- to DDL. Section "What is deliberately not done" below records that boundary.
--
-- New columns
-- -----------
-- `user_id` is the workflow owner. It is NULLABLE here on purpose: the rows
-- this migration inherits (the legacy org-global built-ins) have no single
-- owner until the backfill runs, and making the column NOT NULL now would
-- either reject those rows or force this migration to invent an owner for each
-- user — the exact fan-out we are deferring. It deliberately carries **no
-- foreign key**: a workflow must outlive the account that created it (the same
-- rule 152/175 apply to polymorphic principals and audit columns), so deleting
-- a user must never cascade into deleting or rewriting their workflows. The
-- ownership rule is enforced by the application layer (fail-closed) and, once
-- the backfill has assigned every row an owner, can be tightened to NOT NULL by
-- the backfill migration.
--
-- `builtin_key` is the durable identity of a built-in workflow. Titles are
-- editable and have already been renamed once (`Memory Vitality Scoring` ->
-- `Shadow Forget Scoring` retirement in 130), so title is not a safe identity
-- for de-duplication. `builtin_key` is a stable slug written by the seeding
-- code. It is nullable: existing built-in rows have no key until the seeding /
-- backfill task writes one, and the uniqueness expression below falls back to
-- `title` for them.
--
-- Uniqueness
-- ----------
-- A user must never accumulate two copies of the same built-in workflow. That
-- is the failure mode this migration exists to prevent, because the fan-out
-- creates one copy per user per built-in and a retried/duplicated seeding pass
-- would otherwise silently double them.
--
-- A plain UNIQUE treats NULLs as distinct, so the legacy NULL-owner rows would
-- not collide. Following migrations 152 and 175, a COALESCE folds the NULL
-- principal into a sentinel so the uniqueness claim is total:
--
--   UNIQUE (organization_id,
--           COALESCE(user_id, '000...0'::uuid),
--           COALESCE(builtin_key, title))        -- WHERE is_system
--
-- The COALESCE on the identity means a legacy row (NULL key) de-duplicates by
-- title while a seeded row de-duplicates by its stable key. The two never
-- collide with each other, which is intended: the legacy row and its per-user
-- replacement coexist only during the backfill window.
--
-- What is deliberately not done
-- -----------------------------
--   * No fan-out. No row is copied per user here. See the backfill task.
--   * No `ALTER COLUMN user_id SET NOT NULL` and no validated
--     `CHECK (NOT (is_system AND user_id IS NULL))`. Either would reject the
--     legacy org-global built-ins this migration intentionally leaves in place
--     until the backfill runs, and would also reject the current startup
--     seeding path, which this request rewrites in a separate task. Both land
--     in the backfill migration once every row has an owner.
--
-- Safe backfill (the only one this file performs)
-- ----------------------------------------------
-- A user-created workflow's `created_by` is its owner, so for non-system rows
-- created by a real (non-service) account the owner is provable and the copy
-- is safe. Rows that already carry a `user_id` are left untouched. Rows created
-- by a daemon/service identity are NOT copied: they were created *on behalf of*
-- the org, so their `created_by` is the service account, not a real owner
-- (copying it would hand the row to the daemon). Built-in (`is_system`) rows
-- are excluded entirely — they are the backfill task's fan-out input.
--
-- Rollout safety
-- --------------
-- Additive only: two nullable columns, one partial unique index, two ordinary
-- indexes and a bounded UPDATE over non-system rows. No constraint is added
-- that can reject an existing row. With no code change the table behaves
-- exactly as before; the new columns are simply populated for rows whose owner
-- is provable.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

-- ── Columns ───────────────────────────────────────────────────────────────

ALTER TABLE schedules ADD COLUMN IF NOT EXISTS user_id UUID;
ALTER TABLE schedules ADD COLUMN IF NOT EXISTS builtin_key TEXT;

COMMENT ON COLUMN schedules.user_id IS
    'Workflow owner. Exactly one user per row in the end state. No FK on purpose: a workflow outlives its owner''s account.';
COMMENT ON COLUMN schedules.builtin_key IS
    'Durable identity slug for a built-in workflow (stable across title edits). NULL for user-created workflows and for pre-backfill built-ins.';

-- A key, when present, must identify something: an empty slug would make the
-- uniqueness expression collapse to '' and dedupe unrelated built-ins.
ALTER TABLE schedules
    DROP CONSTRAINT IF EXISTS schedules_builtin_key_nonempty;
ALTER TABLE schedules
    ADD CONSTRAINT schedules_builtin_key_nonempty
    CHECK (builtin_key IS NULL OR length(btrim(builtin_key)) > 0);

-- ── Uniqueness: one copy of each built-in per user ────────────────────────

-- COALESCE on both the nullable principal and the nullable identity, so the
-- uniqueness claim is total. Partial on is_system so it only governs built-ins;
-- a user may legitimately keep several hand-made workflows with the same title.
CREATE UNIQUE INDEX IF NOT EXISTS uniq_schedules_builtin_per_user
    ON schedules (
        organization_id,
        COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid),
        COALESCE(builtin_key, title)
    )
    WHERE is_system = true;

-- ── Supporting indexes ────────────────────────────────────────────────────

-- Every user-plane workflow query is (organization_id, user_id); this is that
-- exact predicate. Partial so the transitional NULL-owner rows are not indexed.
CREATE INDEX IF NOT EXISTS idx_schedules_org_user
    ON schedules (organization_id, user_id)
    WHERE user_id IS NOT NULL;

-- Reverse lookup: "which built-in is this user's copy?" used by seeding.
CREATE INDEX IF NOT EXISTS idx_schedules_builtin_key
    ON schedules (organization_id, user_id, builtin_key)
    WHERE builtin_key IS NOT NULL;

-- ── Provably-safe backfill (no fan-out) ───────────────────────────────────

-- Non-system workflows created by a real account: created_by is the owner.
-- Excludes (a) rows that already have an owner, (b) system/built-in rows (the
-- fan-out input), and (c) rows whose creator is the daemon or a daemon-service
-- identity, where created_by is not a user owner.
UPDATE schedules s
SET user_id = s.created_by
FROM users u
WHERE s.user_id IS NULL
  AND s.is_system IS NOT TRUE
  AND s.created_by IS NOT NULL
  AND u.id = s.created_by
  AND u.role <> 'daemon'
  AND (u.external_id IS NULL OR u.external_id NOT LIKE 'daemon-service:%');
