-- Down migration for 173: remove the per-owner seen marker.
--
-- The partial index depends on the column, so it is dropped first and
-- explicitly. ``archived_at`` and its own index are untouched; only the seen
-- marker and its index go away.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP INDEX IF EXISTS idx_user_files_owner_unseen;

ALTER TABLE user_files DROP COLUMN IF EXISTS seen_at;
