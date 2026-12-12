-- Migration 181: per-session inbox, so a conversation can continue without a
-- new user message.
--
-- Background
-- ----------
-- A chat turn is started by exactly one thing: an HTTP request carrying a user
-- message. Background work (a request settling, a task finishing, a review
-- completing) therefore had no way to re-enter the conversation. The only
-- autonomous turn was deliberately *tool-free*, so when the work it reported had
-- failed, the agent could describe the failure but never correct it. Every
-- established agent loop solves this the same way: an event enqueues input, and
-- if the session is idle the runner starts a turn for it.
--
-- This table is that queue. It is one mechanism for every turn, not a second
-- parallel path: a user message and a system event are both inbox rows, and the
-- turn executor drains them the same way. That is why the table is generic
-- rather than a "reports" table.
--
-- Shape
-- -----
--   * `kind` distinguishes who spoke: 'user' (a real person message) or
--     'system' (a background event the model should treat as an observation,
--     never as an instruction).
--   * `source` names the producer for diagnostics ('chat.stream_v2',
--     'chat.subagent_report', ...).
--   * `content` is the message text the model will see.
--   * `metadata` carries structured provenance (request id, report kind, ...).
--   * `dedupe_key` makes a producer idempotent. A background event is delivered
--     by ``pg_notify``, by a periodic catch-up sweep, and by direct enqueue; all
--     three can describe the same outcome. The key is unique per session, so a
--     replay costs one no-op insert instead of a second continuation.
--   * `claimed_at` marks a row the executor has begun; `completed_at` marks one
--     whose turn finished. A row that is claimed and never completed is
--     recoverable after a restart, exactly like an unfinished `llm_turns` row.
--
-- Ordering is `sequence`, assigned per session at insert time under an advisory
-- lock, so concurrent producers cannot interleave two events out of order.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

CREATE TABLE IF NOT EXISTS llm_session_inbox (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    session_id UUID NOT NULL REFERENCES llm_sessions(id) ON DELETE CASCADE,
    user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    -- Strict order within a session. Assigned at insert time; never rewritten.
    sequence BIGINT NOT NULL,
    kind VARCHAR(16) NOT NULL CHECK (kind IN ('user', 'system')),
    source VARCHAR(64) NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Producer-supplied identity for "this outcome was already queued".
    dedupe_key VARCHAR(200),
    -- The turn this row produced, once the executor picks it up.
    turn_id UUID,
    claimed_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Drain order: oldest unclaimed row for a session.
CREATE INDEX IF NOT EXISTS idx_llm_session_inbox_pending
    ON llm_session_inbox (session_id, sequence)
    WHERE completed_at IS NULL;

-- Recovery: a claimed row whose turn never finished.
CREATE INDEX IF NOT EXISTS idx_llm_session_inbox_claimed
    ON llm_session_inbox (claimed_at)
    WHERE completed_at IS NULL AND claimed_at IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uniq_llm_session_inbox_sequence
    ON llm_session_inbox (session_id, sequence);

-- Idempotent enqueue: the same outcome can arrive from a notification, the
-- catch-up sweep, and a caller, and must still produce exactly one turn.
CREATE UNIQUE INDEX IF NOT EXISTS uniq_llm_session_inbox_dedupe
    ON llm_session_inbox (session_id, dedupe_key)
    WHERE dedupe_key IS NOT NULL;

COMMENT ON TABLE llm_session_inbox IS
    'Per-session input queue drained by the chat turn executor. One row per turn.';

-- Tenant isolation is enforced by `scoped_acquire` in the repository layer
-- (`organization_id` predicate on every statement), exactly like
-- llm_messages / llm_sessions / llm_session_events. Those tables carry no RLS
-- policy, so adding one only here would make this table behave differently from
-- the rest of the session store for no security gain.
