-- Rollback for migration 182: cross-kind fields in stored workflow actions.
--
-- This rollback is a NO-OP, and that is the honest end state.
--
-- The forward migration deleted keys. Their values were the contamination it
-- was written to remove (`agent_type` on script steps, `decision_config` on
-- agent steps, and similar), and the file that carried each one is gone. A
-- rollback cannot recover which rows had which key or what the value was:
--
--   * Re-adding every removed key as JSON null would not restore anything a
--     reader can observe. Postgres `->>` yields SQL NULL for a missing key and
--     for a JSON null alike, and Python `.get(key)` returns None for both, so
--     absence and null are indistinguishable to every consumer. Fabricating
--     nulls would only add noise.
--   * Re-adding the historical values (`agent_type: "lucent"`) would be worse
--     than noise: it would reintroduce the exact field the paired catalog and
--     normalizer changes stopped writing, and the next refresh would remove it
--     again.
--
-- No schema default requires any key to be present. `schedules.actions` has
-- only `NOT NULL DEFAULT '[]'::jsonb`; nothing in the database requires a key
-- inside an element. Therefore this file recreates no keys and touches no row.
--
-- The data loss is permanent and intended: the removed values were wrong for
-- their kind. Rolling the schema chain back does not, and should not, restore
-- them.
--
-- The DO block is not decorative: the runner executes each rollback file with
-- asyncpg's ``execute``, which raises on a file that contains only comments
-- (there is no statement and therefore no command status). This block makes
-- the file executable while still changing nothing.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DO $$
BEGIN
    RAISE NOTICE
        'migration 182 rollback: no-op by design; removed cross-kind fields are not restored';
END $$;
