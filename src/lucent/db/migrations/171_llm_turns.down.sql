-- Down migration for 171: remove the durable turn ledger and per-turn cursor.
--
-- Drops only objects introduced by 171:
--   * the turn ledger itself (execution records belonging to this feature),
--   * the per-turn sequence column and its unique index on
--     `llm_session_events`.
--
-- The event rows themselves — and every llm_messages and llm_sessions row,
-- including conversations in progress at rollback time — are untouched. Losing
-- `turn_seq` removes only the resume cursor: the existing session-global
-- `sequence` replay path still returns the full transcript, and no message row
-- is rewritten or deleted.
--
-- No CASCADE anywhere. If a later migration has grown a dependency on
-- `llm_turns`, the DROP aborts rather than silently deleting that object's data.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP INDEX IF EXISTS uniq_llm_session_events_turn_sequence;

ALTER TABLE llm_session_events
    DROP COLUMN IF EXISTS turn_seq;

DROP INDEX IF EXISTS idx_llm_turns_active_created;
DROP INDEX IF EXISTS idx_llm_turns_session_active;
DROP INDEX IF EXISTS idx_llm_turns_session_started;

DROP TABLE IF EXISTS llm_turns;
