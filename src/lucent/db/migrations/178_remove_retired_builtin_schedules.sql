-- Migration 178: remove the retired Experience Compression and Shadow Forget
-- Scoring built-in workflows.
--
-- Background
-- ----------
-- Both workflows were retired from the built-in set: their definitions are
-- gone from ``lucent.builtin_workflows.BUILTIN_WORKFLOW_KEYS``, their prompts
-- from ``daemon.prompts.system``, and their daemon triggers from the autonomic
-- loop. The rows they already created are still in ``schedules``, though, and
-- they are no longer maintained by any code path. They must be removed so a
-- running system does not keep firing workflows that no longer exist.
--
-- What is deleted
-- ---------------
-- Every copy of those two built-in identities, across every organization and
-- every owner, in all the shapes the data actually has:
--
--   * per-user copies — ``user_id`` set, ``is_system = true``,
--     ``builtin_key`` is the retired key;
--   * legacy org-global copies — ``user_id IS NULL``. These exist in two
--     forms: pre-backfill rows with ``builtin_key IS NULL`` (identity is the
--     default title), and backfill-marked rows whose ``builtin_key`` is
--     ``legacy_org_global:<uuid>`` while the title is still the default;
--   * already-quarantined copies — ``legacy_test_copy:<key>`` and
--     ``daemon_owner_invalid:<key>``. Quarantine moves the workflow under a
--     marker; it does not change *which* workflow it is, so these are the
--     same retired identities wearing a marker. ``legacy_test_copy:`` rows
--     were deliberately flipped to ``is_system = false`` when quarantined, so
--     the quarantine branches match on the marker, not on ``is_system``.
--
-- What is NOT deleted
-- -------------------
-- User-authored schedules are never touched. The only title-based branches
-- require ``is_system = true`` (a built-in row); a user-created row with the
-- same or a similar title has ``is_system = false`` and ``builtin_key`` NULL
-- and cannot match. A user is also free to keep two hand-made workflows with
-- identical titles. The key-based branches match an exact durable identity
-- written only by the seeding/backfill code, so a user cannot collide with
-- them. A *different* built-in (Cognitive Planning, Learning Extraction,
-- Memory Consolidation, Stale Task Reaper, ...) never matches: its key and
-- its default title are not in the retired sets.
--
-- Cascade
-- -------
-- ``schedule_runs_schedule_id_fkey`` is ON DELETE CASCADE, so each deleted
-- schedule takes its run history with it. That history is not preserved or
-- re-homed: a run of a workflow that no longer exists has no owner. The count
-- is reported by RAISE NOTICE *before* the delete so the blast radius is on
-- the record.
--
-- Idempotency
-- -----------
-- The predicate is a pure read of current state; a second run finds no
-- matching rows and deletes nothing. No error is raised either way.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DO $$
DECLARE
    -- Durable identities of the two retired built-ins. These slugs are the
    -- same values written to ``schedules.builtin_key`` by the seeding code
    -- and the backfill; they never change.
    retired_keys CONSTANT text[] := ARRAY[
        'experience_compression',
        'shadow_forget_scoring'
    ];
    -- Default titles, used only to identify pre-backfill / legacy org-global
    -- rows that carry no durable key.
    retired_titles CONSTANT text[] := ARRAY[
        'Experience Compression',
        'Shadow Forget Scoring'
    ];
    doomed_ids uuid[];
    doomed_count bigint;
    cascade_run_count bigint;
    deleted_count bigint;
BEGIN
    -- The CTE returns the exact ids this migration will remove. Keeping the
    -- predicate in one place means the reported ids and the deleted rows can
    -- never diverge.
    WITH doomed AS (
        SELECT s.id
        FROM schedules s
        WHERE
            -- Per-user and org-global copies with the durable key.
            (s.is_system IS TRUE AND s.builtin_key = ANY (retired_keys))
            -- Quarantined copies: the marker names the identity, and
            -- legacy_test_copy rows are intentionally is_system = false.
            OR (
                s.builtin_key LIKE 'legacy_test_copy:%'
                AND split_part(s.builtin_key, ':', 2) = ANY (retired_keys)
            )
            OR (
                s.builtin_key LIKE 'daemon_owner_invalid:%'
                AND split_part(s.builtin_key, ':', 2) = ANY (retired_keys)
            )
            -- Pre-backfill built-ins: no key yet, identity is the default
            -- title, and the row must still be marked as a built-in.
            OR (
                s.is_system IS TRUE
                AND s.builtin_key IS NULL
                AND s.title = ANY (retired_titles)
            )
            -- Legacy org-global rows marked by the backfill: the marker is a
            -- provenance tag, not an identity, so identity is the default
            -- title. Scoped to user_id IS NULL — "org-global" is the shape
            -- this branch exists for.
            OR (
                s.is_system IS TRUE
                AND s.user_id IS NULL
                AND s.builtin_key LIKE 'legacy_org_global:%'
                AND s.title = ANY (retired_titles)
            )
    )
    SELECT COALESCE(array_agg(id ORDER BY id), ARRAY[]::uuid[]), count(*)
      INTO doomed_ids, doomed_count
      FROM doomed;

    -- Report the cascade before it happens, as required: these rows are
    -- removed by the FK, and their history cannot be recovered.
    SELECT count(*)
      INTO cascade_run_count
      FROM schedule_runs
     WHERE schedule_id = ANY (doomed_ids);

    RAISE NOTICE
        'migration 178: % retired built-in schedule row(s) matched; % schedule_runs row(s) will be removed by the FK cascade',
        doomed_count, cascade_run_count;

    IF doomed_count = 0 THEN
        RAISE NOTICE
            'migration 178: nothing to delete (idempotent no-op)';
        RETURN;
    END IF;

    DELETE FROM schedules WHERE id = ANY (doomed_ids);
    GET DIAGNOSTICS deleted_count = ROW_COUNT;

    RAISE NOTICE
        'migration 178: deleted % retired built-in schedule row(s): %',
        deleted_count, array_to_string(doomed_ids, ', ');
END $$;
