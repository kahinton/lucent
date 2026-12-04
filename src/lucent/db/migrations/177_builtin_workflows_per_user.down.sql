-- Rollback for migration 177: per-user ownership for built-in workflows.
--
-- Idempotent in both directions: every drop is IF EXISTS, so re-running this
-- file is a no-op. Dropping `user_id` discards the ownership assigned to
-- user-created workflows by 177's safe backfill and any per-user built-in rows
-- the backfill task has since created. That is the intended cost of a
-- rollback: the pre-177 model had no per-user owner to restore. No workflow
-- row itself is deleted or modified by this file.
--
-- Order matters: indexes that reference a column must go before the column.

DROP INDEX IF EXISTS uniq_schedules_builtin_per_user;
DROP INDEX IF EXISTS idx_schedules_org_user;
DROP INDEX IF EXISTS idx_schedules_builtin_key;

ALTER TABLE schedules DROP CONSTRAINT IF EXISTS schedules_builtin_key_nonempty;

ALTER TABLE schedules DROP COLUMN IF EXISTS builtin_key;
ALTER TABLE schedules DROP COLUMN IF EXISTS user_id;
