-- Down migration for 176: remove template attribution from the usage ledger.
--
-- Drops only what 176 added: the supporting index and the `template_id` column.
-- Backfilled attribution is lost with the column; it could be recomputed from
-- `sandboxes.template_id` only while the sandbox rows still exist. Every other
-- column and the ledger itself are untouched.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP INDEX IF EXISTS idx_resource_usage_events_org_template_started;

ALTER TABLE resource_usage_events
    DROP COLUMN IF EXISTS template_id;
