-- Migration 180: remove the two superseded ``legacy_test_copy:`` schedules.
--
-- Background
-- ----------
-- ``legacy_test_copy:cognitive_planning`` and
-- ``legacy_test_copy:learning_extraction`` were Kyle's personal, script-gated
-- copies of those two built-in workflows, quarantined while the canonical
-- per-user rows were being brought up to the same shape. They are now
-- superseded: the canonical catalog seeded for every human user carries the
-- same two-action gate + model sequence (``_action_sequence`` in
-- ``lucent.builtin_workflows``), and migration 177 gives each user their own
-- ``cognitive_planning`` / ``learning_extraction`` row with ``is_system =
-- true``. Keeping the quarantined copies leaves a paused, duplicate workflow
-- that no code path maintains.
--
-- What is deleted
-- ---------------
-- Only rows whose durable identity is exactly one of the two quarantined
-- copies:
--
--   * ``builtin_key LIKE 'legacy_test_copy:%'`` and the suffix after the first
--     colon is ``cognitive_planning`` or ``learning_extraction``.
--
-- ``builtin_key`` is written only by the seeding/backfill code; a user cannot
-- author it. These rows are ``is_system = false`` by design (quarantine flips
-- the flag), so the predicate deliberately does NOT require ``is_system =
-- true`` — that is the trap migration 178 documented.
--
-- What is NOT deleted
-- -------------------
--   * The canonical per-user rows (``builtin_key = 'cognitive_planning'`` /
--     ``'learning_extraction'``).
--   * Any other quarantined copy (``legacy_test_copy:<other key>``,
--     ``daemon_owner_invalid:%``, ``legacy_org_global:%``).
--   * User-authored schedules. A hand-made row has ``is_system = false`` and
--     ``builtin_key`` NULL, so a near-identical title — even the exact title
--     of the deleted copies — cannot match this predicate.
--
-- Cascade and detach
-- ------------------
-- ``schedule_runs_schedule_id_fkey`` is ON DELETE CASCADE, so each deleted
-- schedule takes its run history with it. The historical ``[Scheduled]``
-- requests those runs produced are NOT touched: there is no FK from
-- ``requests`` to ``schedules``, and ``schedule_runs_request_id_fkey`` points
-- the other way (schedule_runs -> requests). The requests survive detached
-- from any schedule. Both counts are reported by RAISE NOTICE *before* the
-- delete.
--
-- Auth identities
-- ---------------
-- Each ``schedules`` and ``schedule_runs`` row owns one ``auth_ids`` row
-- (``assign_auth_id`` on INSERT), and an AFTER DELETE trigger
-- (``purge_auth_id_for_row``) deletes that auth row when the owning row goes.
-- The FK cascade therefore also purges 1030 auth identities for these copies.
-- A purged auth id that is still referenced elsewhere would abort the delete
-- with an FK violation. Verified against the live database before this file
-- was written: for the doomed rows' auth ids the only remaining reference is
-- ``auth_clearances`` (2 rows, ``ON DELETE CASCADE``), and zero rows in
-- ``requests``, ``tasks`` or any other table reference them. Historical
-- ``[Scheduled]`` requests are safe.
--
-- Idempotency
-- -----------
-- The predicate is a pure read of current state; a second run matches no rows
-- and deletes nothing. The runner opens one transaction per file, so no
-- explicit BEGIN/COMMIT here.

DO $$
DECLARE
    -- Suffixes of the two superseded copies. The full identities are
    -- ``legacy_test_copy:<suffix>``; the suffix is also the canonical
    -- built-in key the copy mirrors.
    superseded_keys CONSTANT text[] := ARRAY[
        'cognitive_planning',
        'learning_extraction'
    ];
    doomed_ids uuid[];
    doomed_count bigint;
    cascade_run_count bigint;
    detached_request_count bigint;
    deleted_count bigint;
BEGIN
    -- One predicate, so the reported ids and the deleted rows can never
    -- diverge.
    WITH doomed AS (
        SELECT s.id
        FROM schedules s
        WHERE s.builtin_key LIKE 'legacy_test_copy:%'
          AND split_part(s.builtin_key, ':', 2) = ANY (superseded_keys)
    )
    SELECT COALESCE(array_agg(id ORDER BY id), ARRAY[]::uuid[]), count(*)
      INTO doomed_ids, doomed_count
      FROM doomed;

    -- Report the blast radius before it happens.
    SELECT count(*)
      INTO cascade_run_count
      FROM schedule_runs
     WHERE schedule_id = ANY (doomed_ids);

    SELECT count(*)
      INTO detached_request_count
      FROM schedule_runs
     WHERE schedule_id = ANY (doomed_ids)
       AND request_id IS NOT NULL;

    RAISE NOTICE
        'migration 180: % superseded legacy_test_copy schedule row(s) matched; % schedule_runs row(s) will be removed by the FK cascade; % historical [Scheduled] request(s) will be detached from a schedule and survive (no FK from requests to schedules)',
        doomed_count, cascade_run_count, detached_request_count;

    IF doomed_count = 0 THEN
        RAISE NOTICE
            'migration 180: nothing to delete (idempotent no-op)';
        RETURN;
    END IF;

    DELETE FROM schedules WHERE id = ANY (doomed_ids);
    GET DIAGNOSTICS deleted_count = ROW_COUNT;

    RAISE NOTICE
        'migration 180: deleted % superseded legacy_test_copy schedule row(s): %',
        deleted_count, array_to_string(doomed_ids, ', ');
END $$;
