-- Rollback migration 170: restore the priority columns and defaults.
--
-- Restores the former type and default for every table that carried a
-- priority column. Existing rows receive the default ('medium'); the original
-- per-row values were not retained when the columns were dropped, so a full
-- data rollback requires the pre-migration snapshot. The daemon-task priority
-- value tags stripped by the up migration are likewise not restored. The `user_interactions`
-- and `schedules` value-domain constraints are recreated under their original
-- names, and the request-ready notification payload again advertises priority.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

ALTER TABLE requests
    ADD COLUMN IF NOT EXISTS priority VARCHAR(8) NOT NULL DEFAULT 'medium';

ALTER TABLE tasks
    ADD COLUMN IF NOT EXISTS priority VARCHAR(8) NOT NULL DEFAULT 'medium';

ALTER TABLE schedules
    ADD COLUMN IF NOT EXISTS priority TEXT DEFAULT 'medium';

ALTER TABLE user_interactions
    ADD COLUMN IF NOT EXISTS priority VARCHAR(8) NOT NULL DEFAULT 'medium';

ALTER TABLE schedules
    DROP CONSTRAINT IF EXISTS valid_priority;

ALTER TABLE schedules
    ADD CONSTRAINT valid_priority CHECK (
        priority IN ('low', 'medium', 'high', 'urgent')
    );

ALTER TABLE user_interactions
    DROP CONSTRAINT IF EXISTS ck_user_interactions_priority;

ALTER TABLE user_interactions
    ADD CONSTRAINT ck_user_interactions_priority CHECK (
        priority IN ('low', 'medium', 'high', 'urgent')
    );

CREATE OR REPLACE FUNCTION notify_request_ready()
RETURNS TRIGGER AS $$
BEGIN
    PERFORM pg_notify(
        'request_ready',
        jsonb_build_object(
            'request_id', NEW.id,
            'organization_id', NEW.organization_id,
            'source', NEW.source,
            'priority', NEW.priority
        )::text
    );
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
