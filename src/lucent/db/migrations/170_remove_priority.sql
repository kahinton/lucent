-- Migration 170: Remove the request/task/schedule/interaction priority concept.
--
-- Background
-- ----------
-- `priority` shipped with the original request queue (015) and was carried
-- into tasks, schedules (016) and user interactions (084). In practice it was
-- never acted on: the dispatcher ordered work by `sequence_order` anyway, and
-- the field only added a second, unenforced ordering key plus UI badges. The
-- scheduler's due-query fell back to `next_run_at`, and the schedule action
-- JSON carried a priority that no executor read.
--
-- What this migration does
-- ------------------------
-- 1. Recreate `notify_request_ready()` without the `priority` key. Dropping
--    `requests.priority` would otherwise break every request insert, because
--    the trigger function still referenced `NEW.priority` (025, 092).
-- 2. Strip stale `priority` keys from `schedules.actions` JSONB so serialized
--    workflow rows stop carrying a field the application no longer models.
-- 3. Drop the priority columns and their value-domain constraints from
--    `requests`, `tasks`, `schedules` and `user_interactions`.
-- 4. Remove the retired priority value tags from `daemon-task` memories.
--    `create_daemon_task` appended the priority as a tag ("low"/"medium"/
--    "high"/"urgent"), so existing daemon tasks would otherwise surface those
--    values as display tags after the concept was removed from the code.
--
-- Ordering after removal
-- ----------------------
-- Task selection and the daemon claim path use `sequence_order, created_at`;
-- request lists use `created_at` / `updated_at`; due schedules use
-- `next_run_at`. These were already the tiebreakers, so ordering stays
-- deterministic and unchanged whenever priorities were equal.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

-- 1. Request-ready notification payload no longer advertises priority.
CREATE OR REPLACE FUNCTION notify_request_ready()
RETURNS TRIGGER AS $$
BEGIN
    PERFORM pg_notify(
        'request_ready',
        jsonb_build_object(
            'request_id', NEW.id,
            'organization_id', NEW.organization_id,
            'source', NEW.source
        )::text
    );
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- 2. Remove priority from existing workflow action definitions.
--    The CASE guard keeps non-object elements (if any ever appear) intact;
--    `jsonb - text` raises "cannot delete from scalar" on a non-object.
UPDATE schedules s
SET actions = (
    SELECT COALESCE(
        jsonb_agg(
            CASE
                WHEN jsonb_typeof(elem) = 'object' THEN elem - 'priority'
                ELSE elem
            END
            ORDER BY ord
        ),
        '[]'::jsonb
    )
    FROM jsonb_array_elements(s.actions) WITH ORDINALITY AS t(elem, ord)
)
WHERE jsonb_typeof(s.actions) = 'array'
  AND EXISTS (
      SELECT 1
      FROM jsonb_array_elements(s.actions) AS e
      WHERE jsonb_typeof(e) = 'object' AND e ? 'priority'
  );

-- 3. Drop the value-domain constraints, then the columns themselves.
ALTER TABLE schedules
    DROP CONSTRAINT IF EXISTS valid_priority;

ALTER TABLE user_interactions
    DROP CONSTRAINT IF EXISTS ck_user_interactions_priority;

ALTER TABLE requests
    DROP COLUMN IF EXISTS priority;

ALTER TABLE tasks
    DROP COLUMN IF EXISTS priority;

ALTER TABLE schedules
    DROP COLUMN IF EXISTS priority;

ALTER TABLE user_interactions
    DROP COLUMN IF EXISTS priority;

-- 4. Daemon tasks are memories tagged with `daemon-task`; the old creation
--    path appended the priority as one more tag. Strip those value tags so no
--    removed-concept data survives in the row.
UPDATE memories
SET tags = ARRAY(
        SELECT t.tag
        FROM unnest(tags) AS t(tag)
        WHERE t.tag NOT IN ('low', 'medium', 'high', 'urgent')
    )
WHERE 'daemon-task' = ANY(tags)
  AND tags && ARRAY['low', 'medium', 'high', 'urgent'];
