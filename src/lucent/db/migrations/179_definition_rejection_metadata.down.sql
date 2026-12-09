-- Rollback for migration 179: definition rejection metadata.
--
-- Genuinely reverses the up migration: the three columns it added are dropped
-- from all five definition tables.
--
-- Data loss is real and unavoidable. Any rejection reason, actor, and
-- timestamp recorded after the up migration lives only in these columns and
-- is destroyed by the DROP. That is inherent to reversing an ADD COLUMN
-- migration: the pre-179 schema had nowhere to keep it. Rows rejected *after*
-- the rollback keeps their ``status = 'rejected'`` — only the reviewer's
-- rationale, actor, and timestamp are lost.
--
-- No content, name, proposal_reason, or proposal_evidence is touched: the
-- definition rows themselves are untouched by this rollback.

DO $$
BEGIN
    RAISE NOTICE
        'migration 179 rollback: dropping rejection_reason/rejected_by/rejected_at; any rejection rationale recorded since 179 will be lost';
END $$;

ALTER TABLE agent_definitions
    DROP COLUMN IF EXISTS rejection_reason,
    DROP COLUMN IF EXISTS rejected_by,
    DROP COLUMN IF EXISTS rejected_at;

ALTER TABLE skill_definitions
    DROP COLUMN IF EXISTS rejection_reason,
    DROP COLUMN IF EXISTS rejected_by,
    DROP COLUMN IF EXISTS rejected_at;

ALTER TABLE hook_definitions
    DROP COLUMN IF EXISTS rejection_reason,
    DROP COLUMN IF EXISTS rejected_by,
    DROP COLUMN IF EXISTS rejected_at;

ALTER TABLE mcp_server_configs
    DROP COLUMN IF EXISTS rejection_reason,
    DROP COLUMN IF EXISTS rejected_by,
    DROP COLUMN IF EXISTS rejected_at;

ALTER TABLE managed_tool_definitions
    DROP COLUMN IF EXISTS rejection_reason,
    DROP COLUMN IF EXISTS rejected_by,
    DROP COLUMN IF EXISTS rejected_at;
