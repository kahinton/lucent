-- Rollback for migration 178: retired built-in schedule rows.
--
-- This migration is NOT reversible in the data sense. It deleted rows; no
-- copy was retained, so there is nothing for this file to restore. A
-- fabricated INSERT here would produce half-state — fresh ids, no ownership
-- provenance, no run history — and would compete with the application's own
-- seeding authority. Deliberately no INSERT below.
--
-- What happens instead depends on the code path the rollback is paired with:
--
--   * On the rollback code path (the matching pre-178 application version),
--     the built-in seeding service re-creates one copy of every built-in in
--     ``BUILTIN_WORKFLOW_KEYS`` for each active human user the next time it
--     runs. Experience Compression and Shadow Forget Scoring are re-created
--     from their definitions by that service — not by this migration.
--
--   * On the post-178 code path (``BUILTIN_WORKFLOW_KEYS`` is just
--     ``cognitive_planning`` and ``learning_extraction``), the seeding service
--     will NOT re-create them: the definitions and prompts are gone. Rolling
--     only the schema back therefore does not bring the two workflows back.
--
-- Historical rows are irrecoverable:
--
--   * ``schedule_runs`` rows for the deleted schedules were removed by
--     ``schedule_runs_schedule_id_fkey ... ON DELETE CASCADE`` and cannot be
--     restored.
--   * The deleted schedules' ids, created/updated timestamps, and per-user
--     ownership are equally gone; any replacements are freshly seeded rows.
--
-- The statement below exists so the rollback runner has real SQL to execute
-- (a comments-only file is an empty query). It changes nothing.

DO $$
BEGIN
    RAISE NOTICE
        'migration 178 rollback: no data restored here; retired built-ins are re-created by the seeding service on the rollback code path, and historical schedule_runs rows cannot be restored';
END $$;
