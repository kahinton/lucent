-- Migration 176: Attribute usage-ledger rows to the sandbox template used.
--
-- Background
-- ----------
-- 174 gave the durable ledger a `user_id` attribution key. `template_id` is the
-- other per-reservation attribution a per-template report needs. It already
-- exists on `sandboxes.template_id` (022:44), but that row is operational: it is
-- deleted with the sandbox, exactly when historical reporting must still work.
-- 174 deliberately deferred the ledger column until a consumer existed; the
-- ledger writer now carries it, so this migration adds it.
--
-- Why a plain UUID and not a foreign key
-- --------------------------------------
-- Same reasoning as `user_id` (174): templates are ordinary lifecycle data and
-- the ledger is designed to outlive them. A FK would either rewrite history on
-- template deletion or force the ledger to be pruned with it.
--
-- Backfill
-- --------
-- Attribute rows whose sandbox row still exists from `sandboxes.template_id`.
-- `sandbox_id` is TEXT (154) while `sandboxes.id` is UUID, so the join casts the
-- sandbox id side. Template launches before this change did not persist
-- `template_id`, so those rows legitimately stay NULL; NULL means "the template
-- is no longer knowable", not "no template was used".
--
-- What a row means
-- ----------------
-- `template_id` is the template the reservation was launched from, snapshotted
-- at close. It is not a live pointer: a deleted template reads as NULL. Like
-- `user_id`, a later close may fill it in but can never blank known attribution.
--
-- Rollout safety
-- --------------
-- Inert and additive: nullable column, no code path blocks on it, and the
-- application writer tolerates its absence only if this migration has not run —
-- so apply it before deploying the matching writer change.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

ALTER TABLE resource_usage_events
    ADD COLUMN IF NOT EXISTS template_id UUID;

-- Attribute rows whose sandbox is still present. The IS NULL guard makes a
-- re-run a no-op and never overwrites attribution recorded by a later close.
UPDATE resource_usage_events e
SET template_id = s.template_id
FROM sandboxes s
WHERE s.id::text = e.sandbox_id
  AND e.template_id IS NULL
  AND s.template_id IS NOT NULL;

-- "This tenant, this template, this period" is the per-template report shape.
CREATE INDEX IF NOT EXISTS idx_resource_usage_events_org_template_started
    ON resource_usage_events (organization_id, template_id, started_at);

COMMENT ON COLUMN resource_usage_events.template_id IS
    'Sandbox template the reservation was launched from, snapshotted at close. Plain UUID with no FK: the ledger outlives templates. NULL means the template is no longer knowable.';
