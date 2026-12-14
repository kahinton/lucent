-- Migration 182: strip cross-kind fields from stored workflow actions.
--
-- Background
-- ----------
-- A workflow is a `schedules` row; each step is an element of its JSONB
-- `actions` array. Every element kind owns a disjoint field set (see
-- `lucent.workflow_actions`), but Postgres only enforces "it is an array".
-- Legacy authoring surfaces stamped fields onto the wrong kind:
--
--   * every catalog gate script carries `agent_type: "lucent"` — `agent_type`
--     belongs to the agent kind, never to a script;
--   * the web update form round-trips a full field list, leaving JSON nulls
--     for fields the chosen kind does not have (`decision_config: null` on an
--     agent action, etc.).
--
-- The in-flight normalizer (`lucent.workflow_actions.normalize_workflow_action`)
-- drops those fields on every write, and the built-in catalog no longer stamps
-- them (see the paired change in `builtin_workflows._action_sequence`). This
-- migration cleans the rows already on disk, so a refresh/backfill cannot be
-- the only thing standing between a stored workflow and a valid shape.
--
-- What this migration does
-- ------------------------
-- For every row whose `actions` is an array, rebuild the array element by
-- element, in original order, removing exactly the keys that are foreign to
-- that element's resolved kind. It removes keys only; it never adds, renames,
-- reorders, or rewrites a value. In particular `execution_config.script` is
-- copied through byte-for-byte.
--
-- Kind resolution mirrors `lucent.task_kinds.resolve_task_kind` and
-- `workflow_actions`:
--
--   1. an explicit, recognized `task_kind` wins;
--   2. otherwise a non-null/non-empty `decision_config`, or the legacy
--      `agent_type = 'decision-step'` sentinel, means decision;
--   3. otherwise a non-null/non-empty `fusion_config` means fusion;
--   4. otherwise agent (the default, including a missing `task_kind`).
--
-- `action_type` is handled first, exactly as the contract does:
--   * `server_function` elements are authored only by the catalog and are
--     left completely untouched;
--   * `user_interaction` is an action type, not a task kind, and is normalized
--     against its own field set.
--
-- Safety guards
-- -------------
--   * Non-object elements (scalars, nulls, nested arrays) are left untouched.
--   * An element naming an unrecognized `task_kind` is left untouched rather
--     than guessed at; the final NOTICE reports how many.
--   * A `script` element with no `execution_config` (or a JSON-null one) is
--     left untouched — a malformed row is reported, not rewritten.
--   * Keys outside the union of every kind's field set are never removed.
--     They are outside the contract's vocabulary, so this migration does not
--     destroy data it cannot attribute. The final NOTICE reports any found.
--   * `IS DISTINCT FROM` means a row that is already clean is not updated at
--     all, so `updated_at` and any audit trail stay put.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

UPDATE schedules AS s
SET actions = rebuilt.actions
FROM (
    SELECT s2.id,
           jsonb_agg(
               CASE
                   -- Not an object: leave the element verbatim.
                   WHEN jsonb_typeof(elem.value) <> 'object' THEN elem.value

                   -- Catalog-owned server function: not a task kind.
                   WHEN COALESCE(NULLIF(elem.value->>'action_type', ''), 'task')
                        = 'server_function' THEN elem.value

                   -- Unrecognized explicit task_kind: leave it for the notice.
                   WHEN resolved.kind IS NULL THEN elem.value

                   -- Malformed script (no execution_config): leave verbatim.
                   WHEN resolved.kind = 'script'
                        AND COALESCE(jsonb_typeof(elem.value->'execution_config'), 'null')
                            = 'null' THEN elem.value

                   -- Otherwise drop exactly the cross-kind keys.
                   ELSE elem.value - resolved.forbidden
               END
               ORDER BY elem.ord
           ) AS actions
    FROM schedules AS s2
    CROSS JOIN LATERAL jsonb_array_elements(s2.actions)
        WITH ORDINALITY AS elem(value, ord)
    CROSS JOIN LATERAL (
        SELECT kind.kind,
               CASE kind.kind
                   WHEN 'agent' THEN ARRAY[
                       'task_kind', 'decision_config', 'fusion_config',
                       'interaction_type', 'requires_response', 'response_prompt',
                       'dedupe_key', 'references', 'metadata', 'body',
                       'include_trigger_context'
                   ]::text[]
                   WHEN 'script' THEN ARRAY[
                       'agent_type', 'agent_definition_id', 'model',
                       'reasoning_effort', 'backend_id', 'remote_target_id',
                       'decision_config', 'fusion_config',
                       'interaction_type', 'requires_response', 'response_prompt',
                       'dedupe_key', 'references', 'metadata', 'body',
                       'include_trigger_context'
                   ]::text[]
                   WHEN 'decision' THEN ARRAY[
                       'backend_id', 'remote_target_id', 'sandbox_template_id',
                       'sandbox_config', 'output_contract', 'output_schema',
                       'fusion_config',
                       'interaction_type', 'requires_response', 'response_prompt',
                       'dedupe_key', 'references', 'metadata', 'body',
                       'include_trigger_context'
                   ]::text[]
                   WHEN 'fusion' THEN ARRAY[
                       'remote_target_id', 'sandbox_template_id',
                       'sandbox_config', 'decision_config',
                       'interaction_type', 'requires_response', 'response_prompt',
                       'dedupe_key', 'references', 'metadata', 'body',
                       'include_trigger_context'
                   ]::text[]
                   WHEN 'user_interaction' THEN ARRAY[
                       'task_kind', 'agent_type', 'agent_definition_id', 'model',
                       'reasoning_effort', 'backend_id', 'remote_target_id',
                       'execution_config', 'sandbox_template_id',
                       'sandbox_config', 'output_contract', 'output_schema',
                       'decision_config', 'fusion_config'
                   ]::text[]
               END AS forbidden
        FROM (
            SELECT CASE
                WHEN COALESCE(NULLIF(elem.value->>'action_type', ''), 'task')
                     = 'user_interaction' THEN 'user_interaction'

                WHEN NULLIF(btrim(COALESCE(elem.value->>'task_kind', '')), '')
                     IS NOT NULL THEN
                    CASE btrim(lower(elem.value->>'task_kind'))
                        WHEN 'agent' THEN 'agent'
                        WHEN 'script' THEN 'script'
                        WHEN 'decision' THEN 'decision'
                        WHEN 'fusion' THEN 'fusion'
                        ELSE NULL   -- unknown: reported, not guessed
                    END

                WHEN (
                        jsonb_typeof(elem.value->'decision_config') = 'object'
                        AND elem.value->'decision_config' <> '{}'::jsonb
                     )
                  OR btrim(lower(COALESCE(elem.value->>'agent_type', '')))
                     = 'decision-step' THEN 'decision'

                WHEN (
                        jsonb_typeof(elem.value->'fusion_config') = 'object'
                        AND elem.value->'fusion_config' <> '{}'::jsonb
                     ) THEN 'fusion'

                ELSE 'agent'
            END AS kind
        ) AS kind
    ) AS resolved
    WHERE jsonb_typeof(s2.actions) = 'array'
    GROUP BY s2.id
) AS rebuilt
WHERE s.id = rebuilt.id
  AND rebuilt.actions IS DISTINCT FROM s.actions;

-- Report the rows this migration deliberately left alone, and any key it does
-- not recognize. On a clean database every count is 0 and this emits nothing
-- worth acting on; on the live data it makes the residue visible in the
-- migration log instead of hiding in a query someone has to remember to run.
DO $$
DECLARE
    scalar_elements      bigint;
    malformed_scripts    bigint;
    unknown_kinds        bigint;
    unknown_keys         text;
BEGIN
    SELECT count(*) FILTER (WHERE jsonb_typeof(elem.value) <> 'object')
         , count(*) FILTER (
               WHERE jsonb_typeof(elem.value) = 'object'
                 AND COALESCE(NULLIF(elem.value->>'action_type', ''), 'task')
                     <> 'server_function'
                 AND NULLIF(btrim(COALESCE(elem.value->>'task_kind', '')), '')
                     = 'script'
                 AND COALESCE(jsonb_typeof(elem.value->'execution_config'), 'null')
                     = 'null'
           )
         , count(*) FILTER (
               WHERE jsonb_typeof(elem.value) = 'object'
                 AND NULLIF(btrim(COALESCE(elem.value->>'task_kind', '')), '')
                     IS NOT NULL
                 AND btrim(lower(elem.value->>'task_kind'))
                     NOT IN ('agent', 'script', 'decision', 'fusion')
           )
      INTO scalar_elements, malformed_scripts, unknown_kinds
    FROM schedules AS s
    CROSS JOIN LATERAL jsonb_array_elements(s.actions)
        WITH ORDINALITY AS elem(value, ord)
    WHERE jsonb_typeof(s.actions) = 'array';

    SELECT string_agg(DISTINCT key, ', ' ORDER BY key)
      INTO unknown_keys
    FROM schedules AS s
    CROSS JOIN LATERAL jsonb_array_elements(s.actions)
        WITH ORDINALITY AS elem(value, ord)
    CROSS JOIN LATERAL jsonb_object_keys(
        CASE WHEN jsonb_typeof(elem.value) = 'object'
             THEN elem.value ELSE '{}'::jsonb END
    ) AS key
    WHERE jsonb_typeof(s.actions) = 'array'
      -- Server functions own a reserve field set by design; those keys are
      -- not "unrecognized", the element is simply not a task kind.
      AND COALESCE(NULLIF(elem.value->>'action_type', ''), 'task')
          <> 'server_function'
      AND key NOT IN (
          'action_type', 'title', 'description', 'prompt', 'instructions',
          'sequence_order',
          'task_kind', 'agent_type', 'agent_definition_id', 'model',
          'reasoning_effort', 'backend_id', 'remote_target_id',
          'execution_config', 'sandbox_template_id', 'sandbox_config',
          'output_contract', 'output_schema', 'decision_config', 'fusion_config',
          'interaction_type', 'requires_response', 'response_prompt',
          'dedupe_key', 'references', 'metadata', 'body',
          'include_trigger_context'
      );

    IF scalar_elements > 0 THEN
        RAISE NOTICE 'migration 182: % non-object action element(s) left untouched',
            scalar_elements;
    END IF;
    IF malformed_scripts > 0 THEN
        RAISE NOTICE 'migration 182: % script element(s) without execution_config left untouched',
            malformed_scripts;
    END IF;
    IF unknown_kinds > 0 THEN
        RAISE NOTICE 'migration 182: % element(s) with unrecognized task_kind left untouched',
            unknown_kinds;
    END IF;
    IF unknown_keys IS NOT NULL THEN
        RAISE NOTICE 'migration 182: unrecognized key(s) left in place: %',
            unknown_keys;
    END IF;
END $$;
