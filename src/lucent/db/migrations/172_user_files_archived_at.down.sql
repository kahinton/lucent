-- Down migration for 172: remove the non-destructive archived state.
--
-- Dropping the column also drops the partial index's predicate, so the index
-- is dropped first and explicitly. No file rows, revisions, or stored objects
-- are affected either way; only the archived marker and its index go away.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP INDEX IF EXISTS idx_user_files_owner_live_unarchived;

ALTER TABLE user_files DROP COLUMN IF EXISTS archived_at;
