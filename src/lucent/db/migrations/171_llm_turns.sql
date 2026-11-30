-- Migration 171: Durable turn ledger and per-turn event sequencing.
--
-- A chat turn is currently owned by the HTTP streaming handler: when the
-- browser socket drops, the handler cancels the model task and the reply is
-- lost (src/lucent/api/routers/chat.py). This migration adds the durable state
-- a server-owned turn executor needs so a turn can outlive its connection and a
-- server restart.
--
--   * `llm_turns` — one row per assistant turn attempt. The row is the
--     cross-process truth for "is a turn in flight", how far its agent loop has
--     committed, and why it stopped. It deliberately does not reuse
--     `_active_chat_turns`, which is process-local and vanishes on restart.
--
--   * `llm_session_events.turn_seq` — the dense, per-turn sequence number a
--     client resumes from. `sequence` stays the session-global order; the
--     existing append-only event log already carries one row per emitted SSE
--     event, so this adds a replay cursor rather than a second event store.
--     Turn-local numbering is allocated in process at enqueue time (no MAX+1
--     round trip per delta) and mirrored to `llm_turns.last_turn_seq`. The one
--     existing UPDATE path (delegated-work report-card freshness) is left
--     untouched; replay treats a report-card row as "refetch", not terminal.
--
-- Ownership follows the adjacent chat tables exactly. `llm_sessions` and
-- `llm_messages` carry organization_id + user_id and every repository read
-- filters on them; no table in this schema uses row-level security. `llm_turns`
-- carries the same pair, denormalised from the session for direct scoping, as
-- `projects` and `task_live_output` do. `llm_session_events` keeps inheriting
-- ownership from its session through a join, which is why it gains a cursor
-- column and no new ownership columns. Data-plane CRUD for `lucent_daemon` on
-- tables created by migrations already comes from 090's ALTER DEFAULT
-- PRIVILEGES, so no explicit GRANT is repeated here (matching 147, 152, 164).
--
-- Existing data is untouched: there is no DML, nothing is added to
-- `llm_messages`, and `turn_seq` is nullable, so events written before this
-- feature — and sessions that are mid-conversation — load exactly as today.
--
-- Additive and inert: nothing reads or writes these objects until the turn
-- executor ships, so this migration changes no behaviour.

CREATE TABLE IF NOT EXISTS llm_turns (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    -- Ownership. organization_id and user_id are denormalised from the owning
    -- session so a turn can be scoped without a join; session_id stays
    -- authoritative.
    organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    session_id UUID NOT NULL REFERENCES llm_sessions(id) ON DELETE CASCADE,
    user_id UUID REFERENCES users(id) ON DELETE SET NULL,

    -- The user message this assistant turn answers. NULL for turns that do not
    -- answer a user message (delegated-work report replies injected into an idle
    -- session). SET NULL, not CASCADE: deleting a message must not erase the
    -- turn's execution record.
    user_message_id UUID REFERENCES llm_messages(id) ON DELETE SET NULL,

    -- queued = accepted, not yet executing; running = the executor holds it;
    -- interrupted = the process stopped mid-turn and boot reconciliation
    -- claimed it. Terminal states are completed, failed, cancelled.
    status VARCHAR(16) NOT NULL DEFAULT 'queued',

    -- Set only by the explicit cancel endpoint. The executor checks it between
    -- steps and cooperatively stops the model stream. A socket close never
    -- sets it.
    cancel_requested_at TIMESTAMPTZ,

    -- Durable agent-loop checkpoint: number of completed steps, where a step is
    -- one finished model call plus its tool calls and results. Resume starts at
    -- the first incomplete step; tool results already recorded are never rerun.
    step_index INTEGER NOT NULL DEFAULT 0,

    -- Highest llm_session_events.turn_seq emitted for this turn. 0 = none yet.
    -- Written after each event append; the replay high-water mark and resume
    -- cursor.
    last_turn_seq INTEGER NOT NULL DEFAULT 0,

    -- Everything needed to (re)start the turn after the HTTP request is gone:
    -- last_message, model, reasoning_effort, agent_id, surface, attachments, etc.
    request JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Resolved execution target, mirrored for status views and reconciliation.
    engine VARCHAR(32),
    model VARCHAR(128),
    reasoning_effort VARCHAR(64),

    error TEXT,

    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_llm_turns_status CHECK (
        status IN (
            'queued', 'running', 'completed', 'failed', 'cancelled', 'interrupted'
        )
    ),
    CONSTRAINT ck_llm_turns_step_index_non_negative CHECK (step_index >= 0),
    CONSTRAINT ck_llm_turns_last_turn_seq_non_negative CHECK (last_turn_seq >= 0),

    -- Idempotent re-attach: a repeated POST for the same user message resolves
    -- to the existing turn instead of minting a second one. NULL
    -- user_message_id rows remain distinct (report replies are not deduplicated
    -- this way).
    CONSTRAINT uniq_llm_turns_session_user_message UNIQUE (session_id, user_message_id)
);

-- Session history: "this session's turns, newest first".
CREATE INDEX IF NOT EXISTS idx_llm_turns_session_started
    ON llm_turns (session_id, started_at DESC NULLS LAST);

-- Active-turn lookup by session. Partial because finished turns are the
-- overwhelming majority and attach/replay only ever ask for live ones. Not
-- UNIQUE: a second turn may be queued behind the running one, and the executor
-- serialises them; that is not a schema invariant.
CREATE INDEX IF NOT EXISTS idx_llm_turns_session_active
    ON llm_turns (session_id)
    WHERE status IN ('queued', 'running');

-- Startup reconciliation: find every turn left live by a stopped process,
-- across all sessions, oldest first.
CREATE INDEX IF NOT EXISTS idx_llm_turns_active_created
    ON llm_turns (status, created_at)
    WHERE status IN ('queued', 'running');

-- Per-turn replay cursor on the existing append-only event log. Legacy rows
-- have no turn_seq and are excluded, so this can be added without updating any
-- row. The unique index also serves ordered replay (eq turn_id, then range
-- turn_seq), so no second index is needed.
ALTER TABLE llm_session_events
    ADD COLUMN IF NOT EXISTS turn_seq INTEGER;

CREATE UNIQUE INDEX IF NOT EXISTS uniq_llm_session_events_turn_sequence
    ON llm_session_events (turn_id, turn_seq)
    WHERE turn_id IS NOT NULL AND turn_seq IS NOT NULL;

COMMENT ON TABLE llm_turns IS
    'Durable ledger of assistant turn attempts. status/step_index/last_turn_seq are the cross-process truth used to re-attach, resume, and reconcile turns after a disconnect or restart.';
COMMENT ON COLUMN llm_turns.user_message_id IS
    'User message the turn answers. NULL for delegated-work report replies. SET NULL so message cleanup does not erase the execution record.';
COMMENT ON COLUMN llm_turns.status IS
    'queued|running|completed|failed|cancelled|interrupted. Only the explicit cancel endpoint sets cancel_requested_at; a socket close does not.';
COMMENT ON COLUMN llm_turns.step_index IS
    'Completed agent-loop steps (model call plus its tool calls and results). Resume starts at the first incomplete step.';
COMMENT ON COLUMN llm_turns.last_turn_seq IS
    'Highest per-turn sequence appended to llm_session_events; 0 means none. Replay high-water mark and resume cursor.';
COMMENT ON COLUMN llm_turns.request IS
    'Durable copy of the submitted turn payload so execution does not depend on the HTTP request that created it.';
COMMENT ON COLUMN llm_session_events.turn_seq IS
    'Dense per-turn sequence allocated by the turn executor at enqueue time; the client resume cursor. NULL for events written before migration 171.';
