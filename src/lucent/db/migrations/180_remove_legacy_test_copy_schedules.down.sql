-- Rollback for migration 180: recreate the two superseded
-- ``legacy_test_copy:`` schedules as DISABLED single-purpose stubs.
--
-- This migration is NOT reversible in the data sense.
--
--   * ``schedule_runs`` rows for the deleted schedules were removed by
--     ``schedule_runs_schedule_id_fkey ... ON DELETE CASCADE`` and are NOT
--     restored. Run history is gone: ``run_count`` and ``last_run_at`` are
--     reset to their birth values (0 / NULL), and no run rows are fabricated.
--   * The original ``created_at`` / ``updated_at`` timestamps, the full
--     two-action gate + model sequences, and the per-row prompt are NOT
--     restored. Recreating them here would duplicate the catalog's authority
--     and silently produce a second runnable copy.
--
-- What this file DOES do: re-create the two rows it deleted, by id, owned by
-- the same user, carrying the same durable ``builtin_key`` so any later
-- cleanup can still find them. Each is a stub: one model action (the
-- workflow's own purpose, no gate script), ``enabled = false``,
-- ``status = 'paused'``, and ``next_run_at = NULL``. It cannot fire unless a
-- human deliberately re-enables it.
--
-- Idempotent: each INSERT is guarded on both ``id`` and ``auth_id``, so a
-- second run inserts nothing.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DO $$
BEGIN
    -- The stub rows reference the live owner and organization; do nothing
    -- where they do not exist (a different environment, or a partially torn
    -- down instance). The rollback must not fail the migration chain.
    IF NOT EXISTS (
        SELECT 1 FROM users WHERE id = '7b2129ec-392c-4787-85b7-184ae8c23ed4'
    ) OR NOT EXISTS (
        SELECT 1 FROM organizations
         WHERE id = '0f9abaa4-7489-47ab-8d6c-7c5be8d69d51'
    ) THEN
        RAISE NOTICE
            'migration 180 rollback: owner user or organization absent; no stub rows re-created';
        RETURN;
    END IF;

    -- auth_id is NOT NULL and unique per schedule. Recreate the recorded
    -- auth rows first if they are gone; nothing else references them.
    INSERT INTO auth_ids (id)
    VALUES ('88abbc61-6441-4fb0-a08f-6bd6eb3b23ea'),
           ('730d7a0c-2107-4ab0-bbac-fd495bc272b3')
    ON CONFLICT (id) DO NOTHING;

    -- Cognitive Planning stub.
    IF NOT EXISTS (
        SELECT 1 FROM schedules
         WHERE id = '2ec64d20-8b1f-48b3-80a8-a477fce7faec'
            OR auth_id = '88abbc61-6441-4fb0-a08f-6bd6eb3b23ea'
    ) THEN
        INSERT INTO schedules (
            id, organization_id, created_by, title, description, agent_type,
            schedule_type, interval_seconds, next_run_at, enabled, status,
            prompt, is_system, trigger_type, trigger_config, request_template,
            actions, review_instructions, auth_id, user_id, builtin_key
        )
        VALUES (
            '2ec64d20-8b1f-48b3-80a8-a477fce7faec',
            '0f9abaa4-7489-47ab-8d6c-7c5be8d69d51',
            '7b2129ec-392c-4787-85b7-184ae8c23ed4',
            'Cognitive Planning (personal, script-gated)',
            'Disabled stub re-created by migration 180 rollback. Run history was NOT restored; enable only deliberately.',
            'lucent',
            'interval',
            900,
            NULL,
            false,
            'paused',
            '',
            false,
            'schedule',
            '{"timezone": "UTC", "schedule_type": "interval", "allow_concurrent": true, "interval_seconds": 900}'::jsonb,
            '{"title": "Cognitive Planning", "title_prefix": "[Scheduled]", "dependency_policy": "strict"}'::jsonb,
            '[{"action_type": "task", "title": "Cognitive Planning", "description": "Disabled stub re-created by migration 180 rollback.", "agent_type": "lucent", "sequence_order": 0}]'::jsonb,
            'Review the generated request and recorded task outputs before approval.',
            '88abbc61-6441-4fb0-a08f-6bd6eb3b23ea',
            '7b2129ec-392c-4787-85b7-184ae8c23ed4',
            'legacy_test_copy:cognitive_planning'
        );
    END IF;

    -- Learning Extraction stub.
    IF NOT EXISTS (
        SELECT 1 FROM schedules
         WHERE id = '5ac30325-ab19-4edc-b276-75bc3b085be4'
            OR auth_id = '730d7a0c-2107-4ab0-bbac-fd495bc272b3'
    ) THEN
        INSERT INTO schedules (
            id, organization_id, created_by, title, description, agent_type,
            schedule_type, interval_seconds, next_run_at, enabled, status,
            prompt, is_system, trigger_type, trigger_config, request_template,
            actions, review_instructions, auth_id, user_id, builtin_key
        )
        VALUES (
            '5ac30325-ab19-4edc-b276-75bc3b085be4',
            '0f9abaa4-7489-47ab-8d6c-7c5be8d69d51',
            '7b2129ec-392c-4787-85b7-184ae8c23ed4',
            'Learning Extraction (personal, script-gated)',
            'Disabled stub re-created by migration 180 rollback. Run history was NOT restored; enable only deliberately.',
            'reflection',
            'interval',
            14400,
            NULL,
            false,
            'paused',
            '',
            false,
            'schedule',
            '{"timezone": "UTC", "schedule_type": "interval", "allow_concurrent": true, "interval_seconds": 14400}'::jsonb,
            '{"title": "Learning Extraction", "title_prefix": "[Scheduled]", "dependency_policy": "strict"}'::jsonb,
            '[{"action_type": "task", "title": "Learning Extraction", "description": "Disabled stub re-created by migration 180 rollback.", "agent_type": "reflection", "sequence_order": 0}]'::jsonb,
            'Review the generated request and recorded task outputs before approval.',
            '730d7a0c-2107-4ab0-bbac-fd495bc272b3',
            '7b2129ec-392c-4787-85b7-184ae8c23ed4',
            'legacy_test_copy:learning_extraction'
        );
    END IF;

    RAISE NOTICE
        'migration 180 rollback: disabled stub rows re-created (run history, original timestamps, gate scripts and prompts are NOT restored)';
END $$;
