-- Down migration for 181: remove the per-session inbox.
--
-- Drops only objects introduced by 181. No message, turn, or session row is
-- touched: the inbox is input queueing, so removing it stops *new* autonomous
-- turns but rewrites nothing that already happened.
--
-- No CASCADE anywhere. If a later migration has grown a dependency on
-- llm_session_inbox, the DROP aborts rather than silently deleting that
-- object's data.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP INDEX IF EXISTS uniq_llm_session_inbox_dedupe;
DROP INDEX IF EXISTS uniq_llm_session_inbox_sequence;
DROP INDEX IF EXISTS idx_llm_session_inbox_claimed;
DROP INDEX IF EXISTS idx_llm_session_inbox_pending;

DROP TABLE IF EXISTS llm_session_inbox;
