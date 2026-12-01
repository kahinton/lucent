-- Migration 173: Per-owner "seen" marker for user files.
--
-- NULL means the owner has not seen the file yet. There is deliberately no
-- backfill: every pre-existing row starts unseen, which is the correct
-- starting point for an owner clearing a backlog.
--
-- ``seen_at`` is orthogonal to ``archived_at``: marking a file seen only
-- writes this column, and archiving only writes ``archived_at``. The unseen
-- badge counts live, unarchived rows for one owner, so the supporting index
-- is partial on exactly those predicates (``deleted_at`` is additionally
-- required by the query and remains a cheap heap filter).
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

ALTER TABLE user_files
    ADD COLUMN IF NOT EXISTS seen_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_user_files_owner_unseen
    ON user_files(organization_id, user_id)
    WHERE seen_at IS NULL AND archived_at IS NULL;

COMMENT ON COLUMN user_files.seen_at IS
  'When the owner marked the file seen. NULL means unseen; existing rows start NULL with no backfill. Marking seen never mutates archived_at, revisions, stored content, or quota accounting.';
