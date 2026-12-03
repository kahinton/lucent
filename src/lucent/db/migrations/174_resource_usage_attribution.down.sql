-- Down migration for 174: remove member attribution from the usage ledger.
--
-- Drops only what 174 added: the supporting index and the `user_id` column.
-- The backfilled attribution is lost with the column; it could be recomputed
-- from `sandboxes.created_by` only while the sandbox rows still exist. Rows that
-- could not be attributed were already NULL and stay NULL in the restored
-- schema. The ledger itself and every other column are untouched.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP INDEX IF EXISTS idx_resource_usage_events_org_user_started;

ALTER TABLE resource_usage_events
    DROP COLUMN IF EXISTS user_id;
