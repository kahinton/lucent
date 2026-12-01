-- Migration 172: Non-destructive "done" state for user-owned files.
--
-- Archiving is a display state, not a deletion: the row, its revisions, and
-- the stored bytes all stay exactly as they are. ``archived_at`` therefore
-- only records when the owner set the state; unarchiving clears it back to
-- NULL. Nothing in the storage or quota accounting reads this column, so an
-- archived file keeps counting toward usage and remains deletable, and a
-- later delete still removes every revision object through the existing
-- delete path.
--
-- The list query filters ``deleted_at IS NULL AND archived_at IS NULL`` and
-- orders by ``updated_at DESC`` for one owner, so the supporting index is
-- partial on exactly those predicates. The ORDER BY in the real query also
-- sorts on the computed ``has_unseen_revision`` first, which can make the
-- planner choose a sort over this index; the choice is recorded by the
-- repository test rather than assumed.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

ALTER TABLE user_files
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_user_files_owner_live_unarchived
    ON user_files(organization_id, user_id, updated_at DESC)
    WHERE deleted_at IS NULL AND archived_at IS NULL;

COMMENT ON COLUMN user_files.archived_at IS
  'When the owner marked the file done. NULL means active. Archiving never mutates revisions, stored content, or quota accounting; deletion remains the destructive operation.';
