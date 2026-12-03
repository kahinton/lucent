-- Migration 174: Attribute usage-ledger rows to the member who caused them.
--
-- Background
-- ----------
-- Migration 154 built `resource_usage_events` as an append-only ledger that
-- outlives sandboxes and tenants, and 155 added managed-tool rows. Every row is
-- attributable to an organization, but nothing on the durable row says which
-- *person* caused the usage. The columns that do know — `sandboxes.created_by`,
-- `tasks.requesting_user_id`, `requests.created_by` — live on operational rows
-- that ordinary cleanup deletes, exactly when a final usage period still has to
-- be produced.
--
-- This migration adds the member attribution key to the ledger itself.
--
-- Why a plain UUID and not a foreign key
-- --------------------------------------
-- `user_id` carries no FK, matching `task_id`, `request_id`,
-- `managed_tool_run_id` and `tool_id` (154:49-50, 155:56-58). Users are deleted
-- by ordinary lifecycle operations, and the ledger exists so usage history
-- survives that deletion. `REFERENCES users(id)` — even with
-- `ON DELETE SET NULL` — would tie the durable row to a row it is designed to
-- outlive: the deletion would either rewrite historical attribution or force the
-- ledger to be pruned with the user.
--
-- `template_id` is deliberately not added here. Template attribution is already
-- persisted on `sandboxes.template_id` (022), so this migration does not
-- duplicate the column. The caveat belongs in the rollout notes: that column is
-- deleted with the sandbox, so it is operational attribution, not durable
-- ledger attribution. If per-template historical reporting is required later,
-- it needs its own ledger column rather than a join to a row that no longer
-- exists.
--
-- Backfill
-- --------
-- Sandbox rows in the ledger are attributed from `sandboxes.created_by`, a
-- column 127 backfilled and the creation path now stamps. The join is by
-- `sandbox_id` and is limited to rows where `user_id IS NULL`, so re-running is a
-- no-op.
--
-- A ledger row whose sandbox row has already been deleted cannot be attributed
-- from anything, and **stays NULL**. That is expected, not a defect: NULL means
-- "the cause is no longer knowable", which is distinct from zero usage. Those
-- rows continue to count toward their organization's cap; they are simply not
-- attributable to an individual.
--
-- What a row means
-- ----------------
-- `user_id` is the member who caused the reservation, snapshotted at write time.
-- It is not a live pointer: a deleted user and an unattributable row both read
-- as NULL. Attribution is best-effort and additive — a close recorded without a
-- caller (a sweeper, a destroy with no tenant context) legitimately has no user,
-- and a later close may fill it in without ever blanking known attribution.
--
-- Rollout safety
-- --------------
-- Inert. This migration is additive: the column is nullable, no code reads
-- `user_id` yet, and no cap or enforcement is enabled by it. Historical rows
-- that cannot be attributed stay NULL and are counted toward the org cap only.
-- The backfill touches only rows whose sandbox still exists, so it cannot invent
-- attribution for usage whose cause has already been cleaned up.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

ALTER TABLE resource_usage_events
    ADD COLUMN IF NOT EXISTS user_id UUID;

-- Attribute the rows whose sandbox is still present. Deleted sandboxes leave
-- NULL by design (see Backfill above); the IS NULL guard makes this a no-op on a
-- re-run and never overwrites attribution recorded by a later close.
-- `sandbox_id` is TEXT (154) while `sandboxes.id` is UUID, so the join casts the
-- id side rather than the ledger side; the ledger may hold non-UUID sandbox
-- identifiers and must not fail to backfill because of one.
UPDATE resource_usage_events e
SET user_id = s.created_by
FROM sandboxes s
WHERE s.id::text = e.sandbox_id
  AND e.user_id IS NULL
  AND s.created_by IS NOT NULL;

-- "This tenant, this person, this period" is the per-member cap and report
-- shape. Leading with organization_id keeps the cross-tenant and org-period
-- scans on the prefix; started_at stays selective on time.
CREATE INDEX IF NOT EXISTS idx_resource_usage_events_org_user_started
    ON resource_usage_events (organization_id, user_id, started_at);

COMMENT ON COLUMN resource_usage_events.user_id IS
    'Member who caused the usage, snapshotted at write time. Plain UUID with no FK: the ledger outlives users. NULL means the cause is no longer knowable, not zero usage.';
