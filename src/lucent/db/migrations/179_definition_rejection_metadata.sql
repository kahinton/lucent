-- Migration 179: Definition rejection metadata
--
-- Rejecting a proposal must preserve *why* it was rejected, who rejected it,
-- and when. Today a rejection is a bare ``status = 'rejected'`` UPDATE: the
-- row and its content survive, but the decision is lost, so the learning
-- extraction loop can neither learn from the rejection nor avoid re-filing the
-- same idea.
--
-- ``proposal_reason`` / ``proposal_evidence`` are NOT reused: they belong to
-- the proposer and describe why the definition was proposed. Overwriting them
-- with a reviewer's rationale would destroy the original justification, and
-- mixing the two provenance streams makes neither trustworthy.
--
-- Columns
-- -------
--   rejection_reason  free-text reviewer rationale. NULL until a rejection is
--                     recorded; the repository refuses to write a rejected row
--                     without a non-empty value. NULL on the handful of rows
--                     rejected before this migration, which is honest: that
--                     reason was never captured and cannot be reconstructed.
--   rejected_by       uuid of the rejecting human, matching approved_by.
--   rejected_at       when the rejection was recorded.
--
-- Nullable on purpose. Existing rows and every non-rejected row keep NULL, and
-- no backfill is attempted — a fabricated reason would be worse than an
-- absent one.
--
-- Idempotent: every ADD COLUMN uses IF NOT EXISTS, so a re-run is a no-op.
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

ALTER TABLE agent_definitions
    ADD COLUMN IF NOT EXISTS rejection_reason TEXT,
    ADD COLUMN IF NOT EXISTS rejected_by UUID,
    ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ;

ALTER TABLE skill_definitions
    ADD COLUMN IF NOT EXISTS rejection_reason TEXT,
    ADD COLUMN IF NOT EXISTS rejected_by UUID,
    ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ;

ALTER TABLE hook_definitions
    ADD COLUMN IF NOT EXISTS rejection_reason TEXT,
    ADD COLUMN IF NOT EXISTS rejected_by UUID,
    ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ;

ALTER TABLE mcp_server_configs
    ADD COLUMN IF NOT EXISTS rejection_reason TEXT,
    ADD COLUMN IF NOT EXISTS rejected_by UUID,
    ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ;

ALTER TABLE managed_tool_definitions
    ADD COLUMN IF NOT EXISTS rejection_reason TEXT,
    ADD COLUMN IF NOT EXISTS rejected_by UUID,
    ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMPTZ;

COMMENT ON COLUMN agent_definitions.rejection_reason IS
  'Reviewer rationale for rejecting this definition; required by the repository when status becomes rejected.';
COMMENT ON COLUMN skill_definitions.rejection_reason IS
  'Reviewer rationale for rejecting this definition; required by the repository when status becomes rejected.';
COMMENT ON COLUMN hook_definitions.rejection_reason IS
  'Reviewer rationale for rejecting this definition; required by the repository when status becomes rejected.';
COMMENT ON COLUMN mcp_server_configs.rejection_reason IS
  'Reviewer rationale for rejecting this definition; required by the repository when status becomes rejected.';
COMMENT ON COLUMN managed_tool_definitions.rejection_reason IS
  'Reviewer rationale for rejecting this definition; required by the repository when status becomes rejected.';

COMMENT ON COLUMN agent_definitions.rejected_by IS
  'User who rejected this definition.';
COMMENT ON COLUMN skill_definitions.rejected_by IS
  'User who rejected this definition.';
COMMENT ON COLUMN hook_definitions.rejected_by IS
  'User who rejected this definition.';
COMMENT ON COLUMN mcp_server_configs.rejected_by IS
  'User who rejected this definition.';
COMMENT ON COLUMN managed_tool_definitions.rejected_by IS
  'User who rejected this definition.';

COMMENT ON COLUMN agent_definitions.rejected_at IS
  'When this definition was rejected.';
COMMENT ON COLUMN skill_definitions.rejected_at IS
  'When this definition was rejected.';
COMMENT ON COLUMN hook_definitions.rejected_at IS
  'When this definition was rejected.';
COMMENT ON COLUMN mcp_server_configs.rejected_at IS
  'When this definition was rejected.';
COMMENT ON COLUMN managed_tool_definitions.rejected_at IS
  'When this definition was rejected.';
