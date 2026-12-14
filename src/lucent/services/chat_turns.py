"""Server-owned chat turn executor.

A chat turn used to be owned by the HTTP streaming handler: the model call ran
inside the ``StreamingResponse`` generator, and a browser socket close cancelled
it (``src/lucent/api/routers/chat.py``). This service takes ownership instead.

What lives here:

* ``TurnLedgerRepository`` — CRUD for the durable ``llm_turns`` row
  (migration 171). The row is the cross-process truth for "a turn is in
  flight", how far its agent loop has committed (``step_index``), and why it
  stopped.
* ``TurnHandle`` — the live, in-process state of one turn: its asyncio task,
  the event-log writer, the dense per-turn ``turn_seq`` counter, the
  subscriber fan-out set, and the accumulated assistant text.
* ``ChatTurnExecutor`` — the singleton registry keyed by turn id, the
  per-session concurrency guard, cancellation, and the internal
  ``subscribe`` / ``history`` API the SSE endpoint consumes.

Ordering invariant: **persist first, notify second.** Every streamed event is
allocated the next ``turn_seq`` at enqueue time (synchronously, so an engine
callback never blocks), handed to a single FIFO writer, written to
``llm_session_events`` (with ``turn_seq``), checkpointed, and only then fanned
out to subscribers. A subscriber that arrives late therefore reads a history
that is no newer than what it will be pushed.

Resumption invariant: the ledger's ``step_index`` / ``last_turn_seq`` move
forward only after the step's events are durable. A step is one model call
plus its tool calls and results; because the agent loop lives inside the
engines, the boundary is observed on the event stream — a complete ``message``
or a ``tool_result`` closes a step. This is the same boundary the design lock in
request 0483d6a0 identified; it is not mid-model-call continuation.

Rollout safety: migration 171 is deployed separately. If ``llm_turns`` or
``llm_session_events.turn_seq`` is absent, the executor runs the turn with
in-memory state only (history still works for the live turn, but nothing is
durable) instead of failing the request. That makes this code inert until the
migration lands.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from typing import Any, Awaitable, Callable
from uuid import UUID

from lucent.db.pool import scoped_acquire_on
from lucent.llm.engine import SessionEvent, SessionEventType
from lucent.logging import get_logger

logger = get_logger("chat.turns")

# How long a claimed inbox row may sit unfinished before startup reconciliation
# treats it as abandoned input. Comfortably longer than any live turn's own
# timeout, so a slow but healthy turn is never preempted.
_INBOX_STALE_SECONDS = 1800

# Ledger statuses (migration 171 CHECK constraint).
TURN_QUEUED = "queued"
TURN_RUNNING = "running"
TURN_COMPLETED = "completed"
TURN_FAILED = "failed"
TURN_CANCELLED = "cancelled"
TURN_INTERRUPTED = "interrupted"

TERMINAL_TURN_STATUSES = frozenset(
    {TURN_COMPLETED, TURN_FAILED, TURN_CANCELLED, TURN_INTERRUPTED}
)
_ACTIVE_TURN_STATUSES = (TURN_QUEUED, TURN_RUNNING)

# Events that close an agent-loop step. A ``message`` is a finished model
# answer; a ``tool_result`` is a finished tool call (the model call that asked
# for it and the result are one step). ``tool_call`` alone is not a boundary —
# starting a tool is not completing the step.
_STEP_BOUNDARY_EVENT_TYPES = frozenset({"message", "tool_result"})

# Events persisted for replay but never rendered live (matches the previous
# ``visible=`` rule in chat.py).
_INVISIBLE_EVENT_TYPES = frozenset({"text_delta", "usage"})

# Live history retained per turn for late subscribers. Large enough for a
# normal turn; the durable rows are the fallback beyond this.
_LIVE_HISTORY_LIMIT = 4000

# Graceful-shutdown budget for finalizing in-flight turns. The compose stack
# sets no ``stop_grace_period`` for the API container, so Docker's default
# 10-second stop timeout applies: SIGTERM, then SIGKILL. Uvicorn runs this
# process's lifespan shutdown inside that window, so the executor reserves 8s
# for turns and leaves the remainder for the DB pool and telemetry teardown.
DEFAULT_SHUTDOWN_BUDGET_SECONDS = 8.0
SHUTDOWN_BUDGET_ENV = "LUCENT_CHAT_TURN_SHUTDOWN_BUDGET"

# The resumed turn's prompt. Fixed text, so resuming the same checkpoint twice
# asks the model the same thing (deterministic reconciliation).
_RESUME_CONTINUATION_PROMPT = (
    "The previous attempt at this turn was interrupted by a server restart. Its "
    "completed steps are replayed above as conversation history. Every tool call "
    "shown there has already been executed and its result is final: do not call "
    "those tools again and do not repeat that work. Continue the same task from "
    "the first step that has not completed, and carry it through to a final "
    "answer for the user."
)

# User-facing notices persisted when a turn cannot be resumed. They are written
# as a durable ``error`` event so replaying the turn shows the person why it
# stopped, instead of leaving a generating-looking row behind.
_NOTICE_NO_CHECKPOINT = (
    "The server restarted before this turn's checkpoint was saved, so the turn "
    "could not be resumed. Everything answered so far is kept above; send your "
    "message again to get a complete reply."
)
_NOTICE_CORRUPT_CHECKPOINT = (
    "This turn's checkpoint was incomplete, so it could not be resumed safely. "
    "Everything answered so far is kept above; send your message again to "
    "continue."
)
_NOTICE_NO_TURN_STATE = (
    "This turn could not be restored after a server restart. Everything answered "
    "so far is kept above; send your message again to continue."
)


def _notice_tool_in_flight(tool: str) -> str:
    return (
        f"This turn was interrupted while the tool {tool!r} was running. Its result "
        "may be lost and the action may have partially completed, so the turn was "
        "not resumed automatically. Check the result of that action before sending "
        "your message again."
    )


def _shutdown_budget_seconds() -> float:
    raw = os.environ.get(SHUTDOWN_BUDGET_ENV)
    if raw:
        try:
            return max(0.5, float(raw))
        except ValueError:
            logger.warning(
                "Ignoring invalid %s=%r; using %.1fs",
                SHUTDOWN_BUDGET_ENV,
                raw,
                DEFAULT_SHUTDOWN_BUDGET_SECONDS,
            )
    return DEFAULT_SHUTDOWN_BUDGET_SECONDS


class TurnExecutionError(Exception):
    """Base error for turn submission / cancellation."""


class TurnAlreadyActiveError(TurnExecutionError):
    """A turn is already running for this session (deterministic rejection)."""

    def __init__(self, session_id: str, turn_id: str):
        self.session_id = session_id
        self.turn_id = turn_id
        super().__init__(
            f"Session {session_id} already has an active turn ({turn_id})"
        )


class TurnNotFoundError(TurnExecutionError):
    """No ledger row (and no live handle) for the requested turn id."""

    def __init__(self, turn_id: str):
        self.turn_id = turn_id
        super().__init__(f"Turn {turn_id} not found")


class ResumeRefusalError(Exception):
    """A live turn that startup reconciliation must not resume.

    ``reason`` is the durable machine code written to ``llm_turns.error``;
    ``message`` is the person-facing explanation persisted as an error event.
    Raising this is the deterministic path for every "cannot resume" case —
    reconciliation always ends such a turn as ``interrupted``.
    """

    def __init__(
        self, reason: str, message: str, *, partial_text: str = ""
    ) -> None:
        self.reason = reason
        self.message = message
        self.partial_text = partial_text
        super().__init__(f"{reason}: {message}")


# ---------------------------------------------------------------------------
# JSON-safe event helpers (moved here from chat.py; re-exported there so the
# existing hardening tests and callers keep importing from the same module).
# ---------------------------------------------------------------------------


def _json_safe(value: Any, depth: int = 0) -> Any:
    """Reduce an arbitrary engine payload to JSON-serializable primitives.

    Engine SDKs hand us live event objects (Copilot SDK event instances,
    LangChain objects, enums, UUIDs, datetimes). Any of them inside a
    persisted ``raw`` makes asyncpg refuse the whole INSERT — under the old
    fire-and-forget persistence that failure was silent, so entire copilot
    sessions persisted nothing. Everything must survive ``json.dumps``.
    """
    if depth > 8:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, depth + 1) for v in value]
    if isinstance(value, (UUID, datetime, date, time)):
        return str(value)
    return str(value)


def _event_raw(event: SessionEvent) -> dict[str, Any]:
    """Build a small JSON-safe raw event summary for persistence."""
    return _json_safe({
        "type": event.type.value if hasattr(event.type, "value") else str(event.type),
        "content": event.content,
        "tool_name": event.tool_name,
        "tool_input": event.tool_input,
        "tool_output": event.tool_output,
        "usage": event.usage,
        "raw": event.raw,
    })


def _hook_event_payload(event: Any) -> dict[str, Any]:
    raw = event.raw if isinstance(event.raw, dict) else {}
    payload = {
        "type": "hook_context",
        "hook": raw.get("hook") or "hook",
        "text": event.content or "",
        "metadata": {k: v for k, v in raw.items() if k != "hook"},
    }
    # Promote structured fields for the hook-call UI (additive; absent when the
    # emitting engine did not supply them, e.g. older persisted events).
    if raw.get("phase"):
        payload["phase"] = raw["phase"]
    if raw.get("trigger_tool"):
        payload["trigger_tool"] = raw["trigger_tool"]
    if raw.get("decision"):
        payload["decision"] = raw["decision"]
    if isinstance(raw.get("file_refs"), list):
        payload["file_refs"] = raw["file_refs"]
    if isinstance(raw.get("memory_count"), int):
        payload["memory_count"] = raw["memory_count"]
    if isinstance(raw.get("memories"), list):
        payload["injected"] = raw["memories"]
    # Decision-model relevance gate (memory.inject_decision_gate_*): surface
    # whether the screen ran and which model it used, plus gated counts and
    # per-memory relevance scores.
    if raw.get("decision_model"):
        payload["decision_model"] = raw["decision_model"]
    if isinstance(raw.get("decision_gated"), int):
        payload["decision_gated"] = raw["decision_gated"]
    if isinstance(raw.get("decision_scores"), dict):
        payload["decision_scores"] = raw["decision_scores"]
    if raw.get("decision_skipped"):
        payload["decision_skipped"] = raw["decision_skipped"]
    # Project-context injection (Projects v2): name/file_count/bytes describe
    # the standing block the engine appended to the system prompt. Promote
    # them like the other structured fields so the chip renders identically on
    # the live SSE payload and on replayed persisted rows.
    if raw.get("name"):
        payload["name"] = raw["name"]
    if isinstance(raw.get("file_count"), int):
        payload["file_count"] = raw["file_count"]
    if isinstance(raw.get("bytes"), int):
        payload["bytes"] = raw["bytes"]
    return payload


def normalize_event(event: SessionEvent) -> dict[str, Any] | None:
    """Map a normalized engine event to the SSE payload (or ``None``).

    This is the exact normalization previously inlined in chat.py's
    ``on_event``; keeping it here is what lets the executor own fan-out while
    the wire contract stays byte-for-byte the same.
    """
    if event.type == SessionEventType.MESSAGE_DELTA:
        return {"type": "text_delta", "text": event.content or ""}
    if event.type == SessionEventType.MESSAGE:
        return {"type": "message", "text": event.content or ""}
    if event.type == SessionEventType.TOOL_CALL:
        tool_input = event.content or ""
        if event.tool_input is not None:
            try:
                tool_input = json.dumps(event.tool_input, default=str)
            except Exception:
                tool_input = str(event.tool_input)
        return {
            "type": "tool_call",
            "tool": event.tool_name or "unknown",
            "input": tool_input,
        }
    if event.type == SessionEventType.TOOL_RESULT:
        return {
            "type": "tool_result",
            "tool": event.tool_name or "unknown",
            "output": event.tool_output or event.content or "",
        }
    if event.type == SessionEventType.USAGE:
        return {"type": "usage"}
    if event.type == SessionEventType.ERROR:
        return {"type": "error", "error": event.content or "Unknown error"}
    if event.type == SessionEventType.OTHER and event.tool_name == "_reasoning":
        return {"type": "reasoning", "text": event.content or ""}
    if event.type == SessionEventType.OTHER and event.tool_name == "_hook":
        return _hook_event_payload(event)
    if event.type == SessionEventType.SESSION_IDLE:
        return None
    return None


def _raw_for_payload(
    payload: dict[str, Any], event: SessionEvent | None
) -> dict[str, Any]:
    """Build the persisted ``raw`` column for a streamed payload.

    Mirrors the previous ``_persist_and_audit`` special cases: hook payloads
    merge into the event summary so reload replays the same chip, and
    interaction prompts (tool approval / user question) carry only the prompt
    itself, which is enough to rebuild the card.
    """
    payload_type = str(payload.get("type") or "")
    if event is None:
        return {"type": payload_type, "raw": payload}
    if payload_type == "hook_context":
        raw = _event_raw(event)
        raw["raw"] = payload
        return raw
    if payload_type.startswith(("tool_approval_", "user_question")):
        return {"type": payload_type, "raw": payload}
    return _event_raw(event)


# ---------------------------------------------------------------------------
# Durable turn ledger
# ---------------------------------------------------------------------------


def _uuid(value: str | UUID | None) -> UUID | None:
    if value is None or isinstance(value, UUID):
        return value
    return UUID(str(value))


class TurnLedgerRepository:
    """SQL access to ``llm_turns`` (migration 171)."""

    def __init__(self, pool: Any):
        self.pool = pool

    async def create_or_get_turn(
        self,
        *,
        turn_id: str,
        org_id: str,
        session_id: str,
        user_id: str | None,
        user_message_id: str | None,
        request: dict[str, Any],
        engine: str | None,
        model: str | None,
        reasoning_effort: str | None,
    ) -> dict[str, Any]:
        async with scoped_acquire_on(
            self.pool, organization_id=org_id, user_id=user_id
        ) as conn:
            row = await conn.fetchrow(
                """INSERT INTO llm_turns (
                       id, organization_id, session_id, user_id, user_message_id,
                       status, request, engine, model, reasoning_effort
                   ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                   ON CONFLICT (session_id, user_message_id) DO UPDATE
                       SET updated_at = NOW()
                   RETURNING *""",
                _uuid(turn_id),
                _uuid(org_id),
                _uuid(session_id),
                _uuid(user_id),
                _uuid(user_message_id),
                TURN_QUEUED,
                request or {},
                engine,
                model,
                reasoning_effort,
            )
        return dict(row)

    async def get_turn(
        self, turn_id: str, *, org_id: str, user_id: str | None = None
    ) -> dict[str, Any] | None:
        async with scoped_acquire_on(
            self.pool, organization_id=org_id, user_id=user_id
        ) as conn:
            row = await conn.fetchrow(
                """SELECT * FROM llm_turns
                   WHERE id = $1 AND organization_id = $2""",
                _uuid(turn_id),
                _uuid(org_id),
            )
        return dict(row) if row else None

    async def get_active_turn(
        self, session_id: str, *, org_id: str
    ) -> dict[str, Any] | None:
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                """SELECT * FROM llm_turns
                   WHERE session_id = $1 AND organization_id = $2
                     AND status = ANY($3::text[])
                   ORDER BY created_at DESC
                   LIMIT 1""",
                _uuid(session_id),
                _uuid(org_id),
                list(_ACTIVE_TURN_STATUSES),
            )
        return dict(row) if row else None

    async def get_latest_turn(
        self, session_id: str, *, org_id: str
    ) -> dict[str, Any] | None:
        """Most recent turn for a session, active or terminal.

        Used when a viewer attaches to a turn that has already finished: the
        full persisted event history still belongs to that turn.
        """
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                """SELECT * FROM llm_turns
                   WHERE session_id = $1 AND organization_id = $2
                   ORDER BY created_at DESC
                   LIMIT 1""",
                _uuid(session_id),
                _uuid(org_id),
            )
        return dict(row) if row else None

    async def mark_running(self, turn_id: str, *, org_id: str) -> None:
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            await conn.execute(
                """UPDATE llm_turns
                   SET status = $3,
                       started_at = COALESCE(started_at, NOW()),
                       updated_at = NOW()
                   WHERE id = $1 AND organization_id = $2
                     AND status = ANY($4::text[])""",
                _uuid(turn_id),
                _uuid(org_id),
                TURN_RUNNING,
                list(_ACTIVE_TURN_STATUSES),
            )

    async def record_progress(
        self, turn_id: str, *, org_id: str, last_turn_seq: int
    ) -> None:
        """Mirror the per-turn event high-water mark (called after a write)."""
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            await conn.execute(
                """UPDATE llm_turns
                   SET last_turn_seq = GREATEST(last_turn_seq, $3),
                       updated_at = NOW()
                   WHERE id = $1 AND organization_id = $2 AND status = $4""",
                _uuid(turn_id),
                _uuid(org_id),
                int(last_turn_seq),
                TURN_RUNNING,
            )

    async def checkpoint_step(
        self,
        turn_id: str,
        *,
        org_id: str,
        step_index: int,
        last_turn_seq: int,
    ) -> None:
        """Persist the post-step checkpoint that resume reads."""
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            await conn.execute(
                """UPDATE llm_turns
                   SET step_index = $3,
                       last_turn_seq = GREATEST(last_turn_seq, $4),
                       updated_at = NOW()
                   WHERE id = $1 AND organization_id = $2 AND status = $5""",
                _uuid(turn_id),
                _uuid(org_id),
                int(step_index),
                int(last_turn_seq),
                TURN_RUNNING,
            )

    async def mark_terminal(
        self,
        turn_id: str,
        *,
        org_id: str,
        status: str,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in TERMINAL_TURN_STATUSES:
            raise ValueError(f"Not a terminal turn status: {status}")
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                """UPDATE llm_turns
                   SET status = $3, error = $4, completed_at = NOW(),
                       updated_at = NOW()
                   WHERE id = $1 AND organization_id = $2
                     AND status = ANY($5::text[])
                   RETURNING *""",
                _uuid(turn_id),
                _uuid(org_id),
                status,
                error,
                list(_ACTIVE_TURN_STATUSES),
            )
        return dict(row) if row else None

    async def request_cancel(
        self, turn_id: str, *, org_id: str, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """Set the cancel flag. **Only the explicit cancel route calls this.**

        A socket close never writes ``cancel_requested_at``; the executor only
        reads it. Returns the row (active or already terminal), or ``None`` when
        the turn does not exist in this organization.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=org_id, user_id=user_id
        ) as conn:
            row = await conn.fetchrow(
                """UPDATE llm_turns
                   SET cancel_requested_at = COALESCE(cancel_requested_at, NOW()),
                       updated_at = NOW()
                   WHERE id = $1 AND organization_id = $2
                     AND status = ANY($3::text[])
                   RETURNING *""",
                _uuid(turn_id),
                _uuid(org_id),
                list(_ACTIVE_TURN_STATUSES),
            )
            if row is None:
                row = await conn.fetchrow(
                    """SELECT * FROM llm_turns
                       WHERE id = $1 AND organization_id = $2""",
                    _uuid(turn_id),
                    _uuid(org_id),
                )
        return dict(row) if row else None

    async def is_cancel_requested(self, turn_id: str, *, org_id: str) -> bool:
        async with scoped_acquire_on(self.pool, organization_id=org_id) as conn:
            requested = await conn.fetchval(
                """SELECT cancel_requested_at IS NOT NULL FROM llm_turns
                   WHERE id = $1 AND organization_id = $2""",
                _uuid(turn_id),
                _uuid(org_id),
            )
        return bool(requested)

    @staticmethod
    async def list_unfinished(pool: Any) -> list[dict[str, Any]]:
        """Every turn a stopped process left ``queued``/``running``.

        The boot-time query: it runs before the server accepts traffic, outside
        any request's tenant context, so it binds the explicit system role
        instead of relying on a scope ContextVar (and deliberately does not set
        one, so the resumed tasks it later spawns inherit no elevated role).
        Each row carries its own ``organization_id``/``user_id`` and every
        downstream query is scoped with those explicit values.
        """
        async with scoped_acquire_on(pool, role="system") as conn:
            rows = await conn.fetch(
                """SELECT * FROM llm_turns
                   WHERE status = ANY($1::text[])
                   ORDER BY created_at ASC""",
                list(_ACTIVE_TURN_STATUSES),
            )
        return [dict(r) for r in rows]

    async def max_event_turn_seq(self, turn_id: str) -> int:
        """Highest persisted per-turn sequence (0 when the turn has no events)."""
        async with scoped_acquire_on(
            self.pool, role="system"
        ) as conn:
            value = await conn.fetchval(
                """SELECT COALESCE(MAX(turn_seq), 0) FROM llm_session_events
                   WHERE turn_id = $1 AND turn_seq IS NOT NULL""",
                _uuid(turn_id),
            )
        return int(value or 0)


# ---------------------------------------------------------------------------
# Live turn state
# ---------------------------------------------------------------------------


@dataclass
class TurnEvent:
    """One persisted-and-fanned-out event for a turn."""

    turn_seq: int
    event_type: str
    payload: dict[str, Any] | None
    visible: bool = True
    row: dict[str, Any] | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "TurnEvent":
        """Reconstruct the streamed payload from a persisted event row.

        Hook and interaction rows store the exact live payload at ``raw.raw``;
        every other row keeps the engine-event summary from ``_event_raw`` and
        is mapped back to the SSE shape here. This is the durable half of the
        subscribe/history API the stream endpoint will consume.
        """
        event_type = str(row.get("event_type") or "")
        raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
        inner = raw.get("raw")
        if isinstance(inner, dict) and inner.get("type"):
            payload = dict(inner)
        else:
            payload = cls._payload_from_summary(event_type, raw, row)
        return cls(
            turn_seq=int(row.get("turn_seq") or 0),
            event_type=event_type,
            payload=payload,
            visible=bool(row.get("visible", True)),
            row=row,
        )

    @staticmethod
    def _payload_from_summary(
        event_type: str, raw: dict[str, Any], row: dict[str, Any]
    ) -> dict[str, Any]:
        text = raw.get("content")
        tool = raw.get("tool_name") or row.get("tool_name") or "unknown"
        if event_type == "text_delta":
            return {"type": "text_delta", "text": text or ""}
        if event_type == "message":
            return {"type": "message", "text": text or ""}
        if event_type == "reasoning":
            return {"type": "reasoning", "text": text or ""}
        if event_type == "tool_call":
            tool_input = raw.get("tool_input")
            if tool_input is not None:
                try:
                    serialized = json.dumps(tool_input, default=str)
                except Exception:
                    serialized = str(tool_input)
            else:
                serialized = text or ""
            return {"type": "tool_call", "tool": tool, "input": serialized}
        if event_type == "tool_result":
            return {
                "type": "tool_result",
                "tool": tool,
                "output": raw.get("tool_output")
                or row.get("tool_output")
                or "",
            }
        if event_type == "error":
            return {
                "type": "error",
                "error": row.get("detail") or text or "Unknown error",
            }
        if event_type == "usage":
            return {"type": "usage"}
        return {"type": event_type}


@dataclass
class TurnSubscription:
    """A live subscriber's queue plus the history it must render first."""

    turn_id: str
    queue: asyncio.Queue
    history: list[TurnEvent] = field(default_factory=list)


@dataclass
class TurnView:
    """What a viewer needs to know about a turn before it attaches.

    ``active`` is the durable truth (the ledger says queued/running), not the
    process-local registry: a turn left ``running`` by a stopped process is
    still reported active so a viewer can replay its persisted history and
    learn that it was interrupted.
    """

    turn_id: str
    session_id: str | None
    status: str
    active: bool
    live: bool
    last_turn_seq: int
    user_message_id: str | None = None
    cancel_requested: bool = False
    cancel_requested_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @classmethod
    def from_handle(cls, handle: "TurnHandle") -> "TurnView":
        return cls(
            turn_id=str(handle.turn_id),
            session_id=str(handle.session_id) if handle.session_id else None,
            status=handle.status,
            active=handle.status in _ACTIVE_TURN_STATUSES,
            live=not handle.task.done() if handle.task is not None else False,
            last_turn_seq=int(handle.last_turn_seq),
            user_message_id=(
                str(handle.spec.session.user_message_id)
                if handle.spec.session.user_message_id
                else None
            ),
            cancel_requested=bool(handle.cancel_requested),
        )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "TurnView":
        status = str(row.get("status") or TURN_INTERRUPTED)
        session_id = row.get("session_id")
        user_message_id = row.get("user_message_id")
        return cls(
            turn_id=str(row.get("id")),
            session_id=str(session_id) if session_id else None,
            status=status,
            active=status in _ACTIVE_TURN_STATUSES,
            live=False,
            last_turn_seq=int(row.get("last_turn_seq") or 0),
            user_message_id=str(user_message_id) if user_message_id else None,
            cancel_requested=row.get("cancel_requested_at") is not None,
            cancel_requested_at=row.get("cancel_requested_at"),
            started_at=row.get("started_at"),
            completed_at=row.get("completed_at"),
        )

    def as_dict(self) -> dict[str, Any]:
        def _iso(value: Any) -> Any:
            return value.isoformat() if hasattr(value, "isoformat") else value

        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "status": self.status,
            "active": self.active,
            "live": self.live,
            "last_turn_seq": self.last_turn_seq,
            "user_message_id": self.user_message_id,
            "cancel_requested": self.cancel_requested,
            "cancel_requested_at": _iso(self.cancel_requested_at),
            "started_at": _iso(self.started_at),
            "completed_at": _iso(self.completed_at),
        }


@dataclass
class TurnStreamEnd:
    """Terminal marker for a viewer stream (never a turn lifecycle change).

    A viewer learns why its stream ended from this frame; the turn's own task
    has already finalized (or was never live in this process). ``partial`` is
    true when the durable transcript only has the text streamed so far.
    """

    turn_id: str
    status: str
    partial: bool = False


# ---------------------------------------------------------------------------
# Startup reconciliation: checkpoint analysis
# ---------------------------------------------------------------------------


@dataclass
class TurnEventAnalysis:
    """The agent-loop state a persisted event log proves, step by step."""

    last_turn_seq: int
    closed_steps: int
    history: list[dict[str, Any]]
    partial_text: str
    #: The tool of a call whose result was never recorded. A step in this state
    #: is genuinely not resumable (see ``_build_resume_plan``).
    unmatched_tool: str | None
    #: ``turn_seq`` runs densely 1..N for a turn. A gap means an event was lost,
    #: so a missing tool result could hide inside it.
    dense: bool
    #: Calls whose results are already recorded, in step order. Resume replays
    #: them as history; it never emits or re-executes them.
    replayed_tool_calls: list[dict[str, Any]]


@dataclass
class ResumePlan:
    """Everything needed to restart a turn without its HTTP request."""

    turn_row: dict[str, Any]
    session_row: dict[str, Any]
    snapshot: dict[str, Any]
    #: First incomplete step: the count of steps the durable log proves closed.
    #: A *lagging* ledger ``step_index`` is ignored in favour of this value.
    step_index: int
    last_turn_seq: int
    message_history: list[dict[str, Any]]
    partial_text: str
    replayed_tool_calls: list[dict[str, Any]]


def _row_raw(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("raw")
    return raw if isinstance(raw, dict) else {}


def _row_text(row: dict[str, Any]) -> str:
    return str(_row_raw(row).get("content") or "")


def _row_tool_input(row: dict[str, Any]) -> str:
    value = _row_raw(row).get("tool_input")
    if value is None:
        value = row.get("tool_input")
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:
        return str(value)


def _row_tool_output(row: dict[str, Any]) -> str:
    value = _row_raw(row).get("tool_output")
    if value is None:
        value = row.get("tool_output")
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:
        return str(value)


def analyze_turn_events(rows: list[dict[str, Any]]) -> TurnEventAnalysis:
    """Reconstruct the completed agent-loop steps from ``llm_session_events``.

    A step closes on ``message`` or ``tool_result`` — the same boundary the
    live writer checkpoints — so ``closed_steps`` is recomputed from durable
    rows instead of trusting a ledger counter that may lag an abrupt kill. A
    tool call with no matching result is *not* counted as closed and is reported
    as ``unmatched_tool``: the one state that cannot be resumed safely.
    """
    seqs = [int(row.get("turn_seq") or 0) for row in rows]
    dense = not rows or seqs == list(range(1, len(seqs) + 1))
    last_seq = max(seqs) if seqs else 0

    closed = 0
    history: list[dict[str, Any]] = []
    message_texts: list[str] = []
    delta_text: list[str] = []
    replayed: list[dict[str, Any]] = []
    pending: list[dict[str, str]] = []
    current_text: list[str] = []

    for row in rows:
        event_type = str(row.get("event_type") or "")
        if event_type == "text_delta":
            text = _row_text(row)
            delta_text.append(text)
            current_text.append(text)
        elif event_type == "message":
            text = _row_text(row) or "".join(current_text)
            current_text = []
            if text.strip():
                message_texts.append(text)
                history.append({"role": "assistant", "content": text})
            closed += 1
        elif event_type == "tool_call":
            pending.append(
                {
                    "tool": str(row.get("tool_name") or "unknown"),
                    "input": _row_tool_input(row),
                }
            )
        elif event_type == "tool_result":
            tool = str(row.get("tool_name") or "unknown")
            call: dict[str, str] | None = None
            for index in range(len(pending) - 1, -1, -1):
                if pending[index]["tool"] == tool:
                    call = pending.pop(index)
                    break
            output = _row_tool_output(row)
            prefix = "".join(current_text).strip()
            current_text = []
            lines: list[str] = []
            if prefix:
                lines.append(prefix)
            if call is not None:
                lines.append(
                    f"Tool call (already executed; result is final): "
                    f"{tool}({call['input']})\nTool result: {output}"
                )
                replayed.append(
                    {"tool": tool, "input": call["input"], "output": output}
                )
            else:
                lines.append(
                    f"Tool result (already executed; result is final): "
                    f"{tool} -> {output}"
                )
            if lines:
                history.append({"role": "assistant", "content": "\n\n".join(lines)})
            closed += 1

    trailing = "".join(current_text).strip()
    if trailing:
        # Text from the interrupted step's open model call: keep it in the
        # transcript so a resumed model continues from it instead of restarting
        # the answer.
        history.append({"role": "assistant", "content": trailing})

    partial_parts = [text for text in message_texts if text.strip()]
    if trailing:
        partial_parts.append(trailing)
    if not partial_parts:
        partial = "".join(delta_text).strip()
    else:
        partial = "\n\n".join(partial_parts)

    unmatched = pending[-1]["tool"] if pending else None
    return TurnEventAnalysis(
        last_turn_seq=last_seq,
        closed_steps=closed,
        history=history,
        partial_text=partial,
        unmatched_tool=unmatched,
        dense=dense,
        replayed_tool_calls=replayed,
    )


def _request_payload(row: dict[str, Any]) -> dict[str, Any]:
    request = row.get("request")
    if isinstance(request, dict):
        return request
    if isinstance(request, str):
        try:
            parsed = json.loads(request)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def build_resume_plan(
    row: dict[str, Any],
    events: list[dict[str, Any]],
    session_row: dict[str, Any] | None,
    *,
    org_id: str,
    user_id: str | None,
) -> ResumePlan:
    """Validate a checkpoint and turn it into a resume plan, or refuse.

    The validation order is deterministic and every failure raises
    :class:`ResumeRefusalError`, so reconciliation always reaches the same outcome
    for the same durable state.
    """
    analysis = analyze_turn_events(events)
    request = _request_payload(row)
    snapshot = request.get("engine_snapshot")

    if not analysis.dense:
        raise ResumeRefusalError(
            "event_log_gap", _NOTICE_CORRUPT_CHECKPOINT,
            partial_text=analysis.partial_text,
        )
    if not isinstance(snapshot, dict) or not snapshot:
        raise ResumeRefusalError(
            "no_checkpoint", _NOTICE_NO_CHECKPOINT,
            partial_text=analysis.partial_text,
        )
    missing = [
        key for key in ("model", "system_prompt")
        if not isinstance(snapshot.get(key), str) or not snapshot.get(key)
    ]
    if missing:
        raise ResumeRefusalError(
            "corrupt_checkpoint", _NOTICE_CORRUPT_CHECKPOINT,
            partial_text=analysis.partial_text,
        )
    if session_row is None:
        raise ResumeRefusalError(
            "session_missing", _NOTICE_NO_TURN_STATE,
            partial_text=analysis.partial_text,
        )

    ledger_step = int(row.get("step_index") or 0)
    ledger_seq = int(row.get("last_turn_seq") or 0)
    if ledger_step > analysis.closed_steps or ledger_seq > analysis.last_turn_seq:
        # The checkpoint claims work the durable log cannot prove. Resuming
        # would replay an incomplete transcript.
        raise ResumeRefusalError(
            "checkpoint_ahead_of_events", _NOTICE_CORRUPT_CHECKPOINT,
            partial_text=analysis.partial_text,
        )
    if analysis.unmatched_tool:
        # The one genuinely non-resumable case: a tool call started, its result
        # was never recorded, so re-issuing the step could run the tool twice
        # or hide a partially applied action.
        raise ResumeRefusalError(
            "tool_call_in_flight",
            _notice_tool_in_flight(analysis.unmatched_tool),
            partial_text=analysis.partial_text,
        )
    if str(request.get("tool_approval_mode") or "") == "ask":
        # A resumed turn has no viewer to answer the approval prompt; silently
        # switching to auto-approval would change the turn's safety contract.
        raise ResumeRefusalError(
            "approval_required",
            "This turn was waiting for your tool approval when the server "
            "restarted. It was not resumed automatically. Send your message "
            "again to continue with approval.",
            partial_text=analysis.partial_text,
        )

    history: list[dict[str, Any]] = []
    original_prompt = snapshot.get("prompt") or snapshot.get("current_user_text") or ""
    if str(original_prompt).strip():
        history.append({"role": "user", "content": str(original_prompt)})
    history.extend(analysis.history)
    if not history:
        # No prompt and no durable step: there is nothing to continue from.
        raise ResumeRefusalError(
            "no_turn_content", _NOTICE_NO_TURN_STATE,
            partial_text=analysis.partial_text,
        )

    return ResumePlan(
        turn_row=row,
        session_row=session_row,
        snapshot=snapshot,
        step_index=analysis.closed_steps,
        last_turn_seq=analysis.last_turn_seq,
        message_history=history,
        partial_text=analysis.partial_text,
        replayed_tool_calls=analysis.replayed_tool_calls,
    )


# Header names that carry credentials. They are never persisted: the snapshot
# stores only whether one existed, and resume mints a fresh short-lived key.
_SENSITIVE_MCP_HEADERS = frozenset(
    {"authorization", "x-api-key", "api-key", "x-auth-token", "x-goog-api-key"}
)


def _strip_mcp_secrets(mcp_config: dict[str, Any] | None) -> dict[str, Any]:
    """Persistable MCP config shape, with no credential material.

    The live config's internal server embeds the person's web-session bearer
    token (``chat._build_mcp_config``). Writing that into ``llm_turns`` would
    put a live credential in a table, in backups, and in every dump. The
    durable copy keeps the server's identity, URL, tools, and non-secret
    headers, plus a ``had_auth`` flag; resume mints its own short-lived key.
    """
    stripped: dict[str, Any] = {}
    for name, server in (mcp_config or {}).items():
        if not isinstance(server, dict):
            stripped[str(name)] = _json_safe(server)
            continue
        headers = server.get("headers") if isinstance(server.get("headers"), dict) else {}
        safe_headers = {
            str(key): _json_safe(value)
            for key, value in headers.items()
            if str(key).lower() not in _SENSITIVE_MCP_HEADERS
        }
        entry: dict[str, Any] = _json_safe({
            key: value
            for key, value in server.items()
            if key not in ("headers", "env", "env_vars")
        })
        entry["headers"] = safe_headers
        entry["had_auth"] = any(
            str(key).lower() in _SENSITIVE_MCP_HEADERS for key in headers
        ) or bool(server.get("env") or server.get("env_vars"))
        stripped[str(name)] = entry
    return stripped


def _combine_resume_text(prior: str, text: str) -> str:
    """Join replayed answer text with the resumed turn's new text, once.

    An engine that replays provider state may return text containing the
    replayed prefix; an engine that continues returns only the new part. Both
    must end up as one assistant message, with nothing from before the restart
    dropped.
    """
    prior = (prior or "").strip()
    text = (text or "").strip()
    if not prior:
        return text
    if not text:
        return prior
    if text.startswith(prior) or prior in text:
        return text
    return f"{prior}\n\n{text}"


@dataclass
class ChatTurnSpec:
    """Everything needed to execute one chat turn without the HTTP request."""

    # Identity / ownership.
    turn_id: str
    session: Any  # chat.PersistentChatSession (duck-typed to avoid a cycle)
    user: dict[str, Any]
    pool: Any

    # Execution target (mirrors the kwargs of engine.run_session_streaming).
    engine: Any
    model: str
    reasoning_effort: str | None
    system_prompt: str
    prompt: str
    mcp_config: dict[str, Any]
    timeout: int
    idle_timeout: int
    provider_session_id: str | None
    resume: bool
    message_history: list[dict[str, Any]] | None
    hooks: list[dict[str, Any]]
    session_state: dict[str, Any] | None
    current_user_text: str
    attachments: list[dict[str, Any]]
    managed_tools: list[dict[str, Any]] | None
    audit_context: dict[str, Any]
    enable_config_discovery: bool
    approval: Any

    # Finalization callbacks. These are the *same code paths* the route used
    # before the extraction, so message ordering, provider-session marking,
    # Handoff mirroring, and session-experience capture are unchanged.
    record_assistant: Callable[[str], Awaitable[None]]
    persist_partial: Callable[[str], Awaitable[None]]
    on_turn_finished: Callable[[], Awaitable[None]]
    error_payload: Callable[[BaseException], dict[str, Any]]

    # Durable copy written to llm_turns.request for restart resumption.
    request: dict[str, Any] = field(default_factory=dict)

    #: The ``llm_session_inbox`` row this turn was started from, if any. Its
    #: completion is what releases the session for the next queued input.
    inbox_id: str | None = None

    # Set only when this spec was reconstructed by startup reconciliation.
    resumed: bool = False
    #: Assistant text already durable before the restart; joined with anything
    #: the resumed run produces so no part of the answer vanishes.
    prior_text: str = ""
    #: Short-lived API key minted for a resumed turn's internal MCP connection.
    #: Revoked when the turn finishes.
    resume_api_key_id: str | None = None

    def resume_snapshot(self) -> dict[str, Any]:
        """The JSON-safe engine invocation a restarted process needs to resume.

        This is the *only* input a resumed turn has besides the durable event
        log, so it captures the exact prompt/system prompt and per-turn options
        the original request used. It is written once, into
        ``llm_turns.request['engine_snapshot']``.
        """
        return _json_safe({
            "engine": getattr(self.engine, "name", None),
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "system_prompt": self.system_prompt,
            "prompt": self.prompt,
            # Credential-free shape only: resume mints its own short-lived key.
            "mcp_config": _strip_mcp_secrets(self.mcp_config),
            "timeout": self.timeout,
            "idle_timeout": self.idle_timeout,
            "hooks": self.hooks or [],
            "session_state": self.session_state,
            "current_user_text": self.current_user_text,
            "attachments": self.attachments or [],
            "managed_tools": self.managed_tools,
            "enable_config_discovery": bool(self.enable_config_discovery),
            "provider_session_id": None,
            # Managed-tool execution and tool auditing resolve their principal
            # from the audit context; a resumed run inherits these so managed
            # tools keep working after a restart.
            "audit_context": {
                key: self.audit_context.get(key)
                for key in (
                    "agent_definition_id",
                    "user_role",
                    "engine_backend",
                    "skill_names",
                )
                if self.audit_context.get(key) is not None
            },
        })


def _transcript_event(metadata: dict[str, Any]) -> dict[str, Any]:
    """Compact provenance for a background event's transcript row.

    The renderer shows a background event as one collapsed line ("a message came
    back from <request>") that expands on demand, and links out to whatever
    produced it. That needs three things, all of which the producer already wrote
    onto the queue row: what to call it, which kind of outcome it was, and where
    to point.

    Only these fields travel. The row's full input text is the message body, and
    its ``guidance`` is addressed to the model — surfacing that in a rendered row
    would put "diagnose it before you describe it" in front of the person as text
    about them.
    """
    request_id = str(metadata.get("request_id") or "").strip()
    task_id = str(metadata.get("task_id") or "").strip()
    kind = str(metadata.get("report_kind") or "").strip()
    event: dict[str, Any] = {
        "report_kind": kind,
        "headline": str(metadata.get("headline") or "").strip(),
    }
    if request_id:
        event["request_id"] = request_id
        # Task outcomes land on the activity page anchored to the task row, the
        # same deep link Handoff references use, so the click lands on the work
        # that reported rather than at the top of its request.
        event["url"] = (
            f"/activity/{request_id}#task-{task_id}" if task_id else f"/activity/{request_id}"
        )
    if task_id:
        event["task_id"] = task_id
    # A request-level outcome names the request; a task-level one names the task
    # and still points at its request, which is where the work is reviewed.
    status = kind.split(".", 1)[1] if "." in kind else kind
    if kind.startswith("request."):
        event["subject"] = "request"
    elif kind.startswith("task."):
        event["subject"] = "task"
    if status:
        event["status"] = status
    return event


class TurnHandle:
    """Live, in-process state of one executing turn."""

    def __init__(self, spec: ChatTurnSpec):
        self.spec = spec
        self.turn_id = spec.turn_id
        self.session_id = spec.session.session_id
        self.status = TURN_QUEUED
        self.task: asyncio.Task | None = None
        self.cancel_requested = False
        self.shutdown = False
        # Set while the service is finalizing; the event writer must not
        # cancel the task once it has started its own drain.
        self.finalizing = False
        self.step_index = 0
        self.last_turn_seq = 0
        self.result_recorded = False
        self.channel_open = False
        self.resumed = bool(spec.resumed)
        self.prior_text = spec.prior_text or ""

        self._seq = 0
        self.streamed_parts: list[str] = []
        self.streamed_message_parts: list[str] = []
        self.tool_call_inputs: dict[str, Any] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._ring: deque[TurnEvent] = deque(maxlen=_LIVE_HISTORY_LIMIT)
        self.log: TurnEventLog | None = None

    # -- event emission ----------------------------------------------------

    def next_turn_seq(self) -> int:
        self._seq += 1
        return self._seq

    def on_event(self, event: SessionEvent) -> None:
        """Engine callback: normalize, accumulate, enqueue (never blocks)."""
        payload = normalize_event(event)
        if payload is None:
            return
        payload_type = payload["type"]
        if payload_type == "text_delta":
            self.streamed_parts.append(payload["text"])
        elif payload_type == "message" and payload["text"]:
            self.streamed_message_parts.append(payload["text"])
        elif payload_type == "tool_call" and event.tool_name:
            self.tool_call_inputs[event.tool_name] = (
                event.tool_input or payload.get("input")
            )
        # Usage is persisted for accounting but was never rendered live.
        self.emit_payload(payload, event=event, fanout=payload_type != "usage")

    def emit_payload(
        self,
        payload: dict[str, Any],
        *,
        event: SessionEvent | None = None,
        fanout: bool = True,
        persist: bool = True,
    ) -> None:
        if self.log is None:
            return
        self.log.enqueue(
            self.next_turn_seq(), payload, event, fanout=fanout, persist=persist
        )

    def emit_interaction(self, payload: dict[str, Any]) -> None:
        """Interaction prompts: stream to the browser and persist the card."""
        self.emit_payload(payload, event=None)

    def partial_text(self) -> str:
        """Assistant text observed so far (complete messages win over deltas).

        For a resumed turn the text replayed from the checkpoint is included
        first, so finalizing after a second interruption still keeps everything
        the person had already seen.
        """
        observed = (
            "".join(self.streamed_message_parts).strip()
            or "".join(self.streamed_parts).strip()
        )
        return _combine_resume_text(self.prior_text, observed) if self.prior_text else observed

    # -- subscription ------------------------------------------------------

    def subscribe(self, after_turn_seq: int = 0) -> TurnSubscription:
        """Register a subscriber and snapshot history atomically.

        Deliberately synchronous: no ``await`` can run between adding the queue
        and reading the ring, so a subscriber can never miss an event that was
        already persisted.
        """
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.add(queue)
        history = [r for r in self._ring if r.turn_seq > after_turn_seq]
        if self.status in TERMINAL_TURN_STATUSES:
            # Turn already finished before this subscriber arrived.
            queue.put_nowait(None)
        return TurnSubscription(
            turn_id=self.turn_id, queue=queue, history=history
        )

    def unsubscribe(self, subscription: TurnSubscription) -> None:
        self._subscribers.discard(subscription.queue)

    def _fanout(self, record: TurnEvent) -> None:
        self._ring.append(record)
        dead: list[asyncio.Queue] = []
        for queue in self._subscribers:
            try:
                queue.put_nowait(record)
            except RuntimeError:  # queue bound to a closed loop
                dead.append(queue)
        for queue in dead:
            self._subscribers.discard(queue)

    def close(self) -> None:
        for queue in list(self._subscribers):
            with contextlib.suppress(RuntimeError):
                queue.put_nowait(None)
        self._subscribers.clear()

    # -- cancellation ------------------------------------------------------

    def interrupt_engine(self) -> None:
        """Request cooperative interruption of the in-flight model stream.

        The engines do not expose a cancellation token, so the cooperative
        interruption is an asyncio cancellation delivered at the next await
        point. The executor catches ``CancelledError`` and finalizes the turn as
        cancelled; the DB flag remains the source of truth.
        """
        if self.task is not None and not self.task.done() and not self.finalizing:
            self.task.cancel()

    def engine_kwargs(self) -> dict[str, Any]:
        spec = self.spec
        return {
            "model": spec.model,
            "system_message": spec.system_prompt,
            "prompt": spec.prompt,
            "mcp_config": spec.mcp_config,
            "on_event": self.on_event,
            "timeout": spec.timeout,
            "idle_timeout": spec.idle_timeout,
            "reasoning_effort": spec.reasoning_effort,
            "provider_session_id": spec.provider_session_id,
            "resume": spec.resume,
            "message_history": spec.message_history,
            "hooks": spec.hooks,
            "session_state": spec.session_state,
            "current_user_text": spec.current_user_text,
            "approve_permissions": False,
            "attachments": spec.attachments,
            "managed_tools": spec.managed_tools,
            "audit_context": spec.audit_context,
            "enable_config_discovery": spec.enable_config_discovery,
            "approval": spec.approval,
        }


class TurnEventLog:
    """Single FIFO writer: persist → checkpoint → fan out, strictly in order."""

    def __init__(
        self,
        handle: TurnHandle,
        *,
        ledger_enabled: bool,
    ):
        self.handle = handle
        self.ledger_enabled = ledger_enabled
        self._queue: asyncio.Queue[
            tuple[int, dict, SessionEvent | None, bool, bool] | None
        ] = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._ledger = TurnLedgerRepository(handle.spec.pool)

    def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._run())

    def enqueue(
        self,
        seq: int,
        payload: dict[str, Any],
        event: SessionEvent | None,
        *,
        fanout: bool,
        persist: bool = True,
    ) -> None:
        self._queue.put_nowait((seq, payload, event, fanout, persist))

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                seq, payload, event, fanout, persist = item
                try:
                    # Persist first (and checkpoint after a completed step),
                    # then notify — so a late subscriber never sees an event
                    # that is not yet durable.
                    if persist:
                        await self._persist(seq, payload, event)
                        await self._checkpoint(seq, payload)
                    if fanout:
                        self.handle._fanout(
                            TurnEvent(
                                turn_seq=seq,
                                event_type=str(payload.get("type") or ""),
                                payload=payload,
                                visible=str(payload.get("type"))
                                not in _INVISIBLE_EVENT_TYPES,
                            )
                        )
                except Exception:
                    logger.exception(
                        "Failed to persist chat turn event (turn=%s seq=%s type=%s)",
                        self.handle.turn_id,
                        seq,
                        payload.get("type"),
                    )
            finally:
                self._queue.task_done()

    async def _persist(
        self, seq: int, payload: dict[str, Any], event: SessionEvent | None
    ) -> None:
        spec = self.handle.spec
        repo = spec.session.repo
        session_id = spec.session.session_id
        if repo is None or not session_id:
            return
        payload_type = str(payload.get("type") or "")
        org_id = str(spec.user["organization_id"])
        user_id = str(spec.user.get("id") or "") or None
        row = await repo.add_event(
            session_id,
            org_id=org_id,
            user_id=user_id,
            turn_id=self.handle.turn_id,
            message_id=spec.session.user_message_id,
            event_type=payload_type,
            tool_name=payload.get("tool") or (event.tool_name if event else None),
            tool_input=(event.tool_input if event else None) or payload.get("input"),
            tool_output=(event.tool_output if event else None)
            or payload.get("answer")
            or payload.get("decision"),
            detail=payload.get("question")
            or payload.get("text")
            or payload.get("error"),
            raw=_raw_for_payload(payload, event),
            visible=payload_type not in _INVISIBLE_EVENT_TYPES,
            turn_seq=seq if self.ledger_enabled else None,
        )
        if event is not None and event.type == SessionEventType.USAGE and event.usage:
            from lucent.db.token_usage import TokenUsageRepository

            await TokenUsageRepository(spec.pool).record(
                organization_id=org_id,
                user_id=user_id,
                session_id=session_id,
                turn_id=self.handle.turn_id,
                message_id=spec.session.user_message_id,
                model=spec.model,
                engine=spec.engine.name,
                usage=event.usage,
            )
            return
        if (
            event is not None
            and getattr(spec.engine, "name", None)
            and payload_type == "tool_result"
        ):
            await self._audit_tool_result(payload, event, row)

    async def _audit_tool_result(
        self, payload: dict[str, Any], event: SessionEvent, row: dict[str, Any]
    ) -> None:
        spec = self.handle.spec
        try:
            from lucent.llm.engine_registry import capabilities_for

            if not capabilities_for(spec.engine).native_agent_loop:
                return
            from lucent.db.tool_audit import ToolAuditRepository, classify_tool_result

            output = event.tool_output or payload.get("output") or ""
            status, failure_class, error_message = classify_tool_result(output)
            tool_name = payload.get("tool") or event.tool_name or "unknown"
            await ToolAuditRepository(spec.pool).log_tool_call(
                tool_name=tool_name,
                status=status,
                source="chat.stream_v2.session_event",
                input_payload=self.handle.tool_call_inputs.get(tool_name, {}),
                output_payload=output,
                failure_class=failure_class,
                error_message=error_message,
                context={
                    **spec.audit_context,
                    "llm_event_id": str(row["id"]),
                },
            )
        except Exception:
            logger.debug("Failed to audit chat tool event", exc_info=True)

    async def _checkpoint(self, seq: int, payload: dict[str, Any]) -> None:
        if not self.ledger_enabled:
            return
        org_id = str(self.handle.spec.user["organization_id"])
        self.handle.last_turn_seq = max(self.handle.last_turn_seq, seq)
        payload_type = str(payload.get("type") or "")
        if payload_type in _STEP_BOUNDARY_EVENT_TYPES:
            # A completed step: one model call plus its tool calls/results.
            # The events are already durable by the time this runs.
            self.handle.step_index += 1
            await self._ledger.checkpoint_step(
                self.handle.turn_id,
                org_id=org_id,
                step_index=self.handle.step_index,
                last_turn_seq=seq,
            )
        else:
            await self._ledger.record_progress(
                self.handle.turn_id, org_id=org_id, last_turn_seq=seq
            )
        # Between-step cancellation check: never begin the next step once the
        # explicit cancel flag is set.
        if self.handle.cancel_requested and not self.handle.finalizing:
            self.handle.interrupt_engine()

    async def drain(self) -> None:
        """Wait for every queued event, then stop the writer.

        Mirrors ``EventPersistBridge.drain_and_stop``: an engine callback can
        still fire while the drain is already running (an MCP transport tearing
        down, an abort-path callback), so a bounded re-drain sweeps anything
        that races the stop sentinel instead of silently stranding it.
        """
        while True:
            await self._queue.join()
            if self._queue.empty():
                break
        self._queue.put_nowait(None)
        if self._worker_task is not None:
            with contextlib.suppress(Exception):
                await self._worker_task
        if not self._queue.empty():
            logger.warning(
                "Chat turn %s: %d late event(s) raced the stop sentinel; sweeping",
                self.handle.turn_id,
                self._queue.qsize(),
            )
            self.start()
            while True:
                await self._queue.join()
                if self._queue.empty():
                    break
            self._queue.put_nowait(None)
            if self._worker_task is not None:
                with contextlib.suppress(Exception):
                    await self._worker_task


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


class ChatTurnExecutor:
    """In-process registry and owner of executing chat turns."""

    def __init__(self) -> None:
        self._turns: dict[str, TurnHandle] = {}
        self._by_session: dict[str, str] = {}
        self._session_counts: dict[str, int] = {}
        self._submitting: set[str] = set()
        self._ledger_ready: bool | None = None
        self._stopping = False

    # -- readiness / lifecycle --------------------------------------------

    async def _ledger_available(self, pool: Any, org_id: str | None) -> bool:
        """Probe migration 171 once per process (rollout-safe).

        ``org_id`` is ``None`` during boot reconciliation, which runs before any
        request context exists; the probe then binds the explicit system role
        for its two catalog reads only.
        """
        if self._ledger_ready is not None:
            return self._ledger_ready
        try:
            async with scoped_acquire_on(
                pool,
                organization_id=org_id,
                role=None if org_id else "system",
            ) as conn:
                has_table = await conn.fetchval(
                    "SELECT to_regclass('public.llm_turns') IS NOT NULL"
                )
                has_cursor = await conn.fetchval(
                    """SELECT EXISTS(
                           SELECT 1 FROM information_schema.columns
                           WHERE table_name = 'llm_session_events'
                             AND column_name = 'turn_seq'
                       )"""
                )
            self._ledger_ready = bool(has_table and has_cursor)
        except Exception:
            logger.warning(
                "Chat turn ledger probe failed; turns will run without durable "
                "checkpointing",
                exc_info=True,
            )
            # Do NOT cache a transient/invalid probe: a later submit must be
            # able to discover the ledger once the database or migration is
            # available.
            return False
        if not self._ledger_ready:
            logger.warning(
                "llm_turns ledger is not present (migration 171 not applied); "
                "chat turns run with in-memory state only"
            )
        return self._ledger_ready

    async def start(self) -> None:
        """Lifespan hook. The executor needs no external resource yet.

        Startup *reconciliation* is a separate, explicit call
        (:meth:`reconcile_on_startup`) because it must run only after the pool,
        secret provider, runtime settings, and model registry are ready — but
        still before the app accepts traffic.
        """
        self._stopping = False

    # -- startup reconciliation -------------------------------------------

    async def reconcile_on_startup(
        self,
        pool: Any,
        *,
        engine_resolver: Callable[..., Awaitable[Any]] | None = None,
    ) -> dict[str, int | bool]:
        """Resolve every turn a stopped process left ``queued``/``running``.

        Runs once, before the server serves traffic. For each row:

        * resumable checkpoint -> re-enter the agent loop at the first
          incomplete step (``_resume_turn``);
        * missing/corrupt/in-flight checkpoint -> finalize as ``interrupted``,
          preserving partial assistant text as a message and persisting a
          person-facing error event.

        The invariant this method enforces is the one the UI depends on: after
        it returns, **no turn is left in a generating-looking state** — every
        previously active row is either terminal or owned by a live handle.
        """
        summary: dict[str, int | bool] = {
            "scanned": 0,
            "resumed": 0,
            "interrupted": 0,
            "cancelled": 0,
            "errors": 0,
            "skipped": False,
        }
        self._stopping = False
        if not await self._ledger_available(pool, None):
            summary["skipped"] = True
            logger.warning(
                "Chat turn reconciliation skipped: llm_turns ledger unavailable"
            )
            return summary

        from lucent.db.llm_sessions import LLMSessionRepository

        try:
            rows = await TurnLedgerRepository.list_unfinished(pool)
        except Exception:
            logger.exception("Chat turn reconciliation could not list active turns")
            summary["skipped"] = True
            return summary

        session_repo = LLMSessionRepository(pool)
        for row in rows:
            summary["scanned"] = int(summary["scanned"]) + 1
            turn_id = str(row.get("id"))
            org_id = str(row.get("organization_id"))
            user_id = str(row.get("user_id") or "") or None
            try:
                if row.get("cancel_requested_at") is not None:
                    # Cancelled while the process was down: honour it, never
                    # resume a turn the person already stopped.
                    await self._finalize_orphan(
                        row,
                        pool=pool,
                        status=TURN_CANCELLED,
                        reason="cancel_requested",
                        notice="This turn was cancelled before the server restarted.",
                    )
                    summary["cancelled"] = int(summary["cancelled"]) + 1
                    continue

                session_row = await session_repo.get_session(
                    str(row["session_id"]), org_id, user_id=user_id
                )
                events = (
                    await session_repo.list_turn_events(
                        turn_id, org_id, user_id=user_id
                    )
                    if session_row is not None
                    else []
                )
                plan = build_resume_plan(
                    row, events, session_row, org_id=org_id, user_id=user_id
                )
                await self._resume_turn(
                    plan, pool=pool, engine_resolver=engine_resolver
                )
                summary["resumed"] = int(summary["resumed"]) + 1
                logger.info(
                    "Chat turn %s resumed at step %d (replayed %d tool result(s), "
                    "turn_seq>%d)",
                    turn_id,
                    plan.step_index,
                    len(plan.replayed_tool_calls),
                    plan.last_turn_seq,
                )
            except ResumeRefusalError as refusal:
                await self._finalize_orphan(
                    row,
                    pool=pool,
                    status=TURN_INTERRUPTED,
                    reason=refusal.reason,
                    notice=refusal.message,
                    partial_text=refusal.partial_text,
                )
                summary["interrupted"] = int(summary["interrupted"]) + 1
                logger.warning(
                    "Chat turn %s marked interrupted at boot: %s",
                    turn_id,
                    refusal.reason,
                )
            except Exception as exc:  # noqa: BLE001 — one bad turn stops nothing
                logger.exception(
                    "Chat turn %s reconciliation failed; marking interrupted",
                    turn_id,
                )
                await self._finalize_orphan(
                    row,
                    pool=pool,
                    status=TURN_INTERRUPTED,
                    reason=f"reconciliation_error: {exc}",
                    notice=_NOTICE_NO_TURN_STATE,
                )
                summary["errors"] = int(summary["errors"]) + 1

        # Safety net: an active row this pass neither resumed nor finalized
        # must still never render as "generating" after boot.
        try:
            leftovers = await TurnLedgerRepository.list_unfinished(pool)
        except Exception:
            leftovers = []
        for row in leftovers:
            if str(row.get("id")) in self._turns:
                continue
            await self._finalize_orphan(
                row,
                pool=pool,
                status=TURN_INTERRUPTED,
                reason="reconciliation_incomplete",
                notice=_NOTICE_NO_TURN_STATE,
            )
            summary["interrupted"] = int(summary["interrupted"]) + 1
            summary["errors"] = int(summary["errors"]) + 1

        # A claimed inbox row whose turn is gone is input that would otherwise sit
        # behind the queue head forever. Reclaiming it here mirrors what this
        # method just did to the turns themselves: after startup, nothing is left
        # looking like it is being worked on when nothing owns it.
        try:
            reclaimed = await self._reclaim_stale_inbox(pool)
            if reclaimed:
                summary["inbox_reclaimed"] = reclaimed
        except Exception:
            logger.warning(
                "Chat turn reconciliation could not reclaim stale inbox rows",
                exc_info=True,
            )
            summary["errors"] = int(summary["errors"]) + 1

        logger.info("Chat turn startup reconciliation: %s", summary)
        return summary

    @staticmethod
    async def _reclaim_stale_inbox(pool: Any) -> int:
        """Un-claim queue rows whose turn never finished.

        Bounded to rows old enough that no live turn can still be starting them,
        and conditional on the turn not being active in the ledger, so a slow but
        healthy turn is never preempted.
        """
        from lucent.db.session_inbox import SessionInboxRepository

        try:
            async with scoped_acquire_on(pool, role="system") as conn:
                orgs = [
                    row["organization_id"]
                    for row in await conn.fetch(
                        """SELECT DISTINCT organization_id FROM llm_session_inbox
                            WHERE completed_at IS NULL AND claimed_at IS NOT NULL"""
                    )
                ]
        except Exception:
            logger.debug(
                "Could not list organizations with claimed inbox rows", exc_info=True
            )
            return 0
        reclaimed = 0
        inbox = SessionInboxRepository(pool)
        for org_id in orgs:
            reclaimed += await inbox.reclaim_stale(
                organization_id=org_id, older_than_seconds=_INBOX_STALE_SECONDS
            )
        return reclaimed

    async def _resolve_resume_engine(
        self,
        model: str,
        org_id: str,
        pool: Any,
        resolver: Callable[..., Awaitable[Any]] | None,
    ) -> Any:
        if resolver is not None:
            return await resolver(model, org_id, pool)
        from lucent.llm.engine_resolution import resolve_engine

        try:
            resolution = await resolve_engine(model, org_id=org_id, pool=pool)
            return resolution.engine
        except Exception:
            logger.warning(
                "Resume engine resolution failed for model %s; using the "
                "registry default",
                model,
                exc_info=True,
            )
            from lucent.llm import get_engine_for_model

            return get_engine_for_model(model)

    async def _mint_resume_mcp_key(
        self,
        *,
        pool: Any,
        org_id: str,
        user_id: str | None,
        turn_id: str,
        ttl_seconds: int,
    ) -> tuple[str, str]:
        """Mint a short-lived, user-scoped key for a resumed turn's MCP link.

        The live turn used the person's web-session bearer token, which is
        deliberately never persisted. The key is scoped to the turn's owner,
        expires after the turn's own timeout (plus margin), and is revoked when
        the turn finishes.
        """
        from uuid import uuid4

        from lucent.db.api_key import ApiKeyRepository

        if not user_id:
            raise ValueError("resumed turn has no owner to authenticate as")
        record, plaintext = await ApiKeyRepository(pool).create(
            UUID(str(user_id)),
            UUID(str(org_id)),
            f"chat-turn-resume-{turn_id}-{uuid4().hex[:8]}",
            scopes=["read", "write"],
            expires_at=datetime.now(timezone.utc)
            + timedelta(seconds=max(300, int(ttl_seconds) + 900)),
        )
        return str(record["id"]), plaintext

    async def _rebuild_resume_mcp_config(
        self,
        snapshot: dict[str, Any],
        *,
        pool: Any,
        org_id: str,
        user_id: str | None,
        turn_id: str,
    ) -> tuple[dict[str, Any], str | None]:
        """Reconstruct the MCP config for a resumed turn without stored secrets.

        * The internal Lucent server gets a freshly minted short-lived key.
        * An external server whose credential cannot be reconstructed fails the
          resume (``external_mcp_credential``) rather than running the turn with
          tools silently missing or unauthenticated.
        * A server with no credential is re-created from its non-secret fields.
        """
        persisted = snapshot.get("mcp_config")
        if not isinstance(persisted, dict) or not persisted:
            return {}, None

        def _had_auth(entry: dict[str, Any]) -> bool:
            headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
            return bool(entry.get("had_auth")) or any(
                str(key).lower() in _SENSITIVE_MCP_HEADERS for key in headers
            )

        # Validate first, mint second: never leave a minted key behind when a
        # later server makes the whole resume impossible.
        for name, entry in persisted.items():
            if not isinstance(entry, dict):
                continue
            if not entry.get("internal") and _had_auth(entry):
                raise ResumeRefusalError(
                    "external_mcp_credential",
                    "This turn used an external MCP server with a stored "
                    "credential, which cannot be safely reconstructed after a "
                    "restart. Send your message again to continue.",
                )

        rebuilt: dict[str, Any] = {}
        key_id: str | None = None
        for name, entry in persisted.items():
            if not isinstance(entry, dict):
                continue
            headers = {
                str(key): value
                for key, value in (entry.get("headers") or {}).items()
                if str(key).lower() not in _SENSITIVE_MCP_HEADERS
            }
            if entry.get("internal"):
                if _had_auth(entry):
                    try:
                        key_id, plaintext = await self._mint_resume_mcp_key(
                            pool=pool,
                            org_id=org_id,
                            user_id=user_id,
                            turn_id=turn_id,
                            ttl_seconds=int(snapshot.get("timeout") or 600),
                        )
                    except Exception as exc:
                        raise ResumeRefusalError(
                            "credential_unavailable",
                            "A fresh credential could not be issued to resume "
                            "this turn's tools. Everything answered so far is "
                            "kept above; send your message again to continue.",
                        ) from exc
                    headers["Authorization"] = f"Bearer {plaintext}"
                rebuilt[str(name)] = {
                    "type": entry.get("type") or "http",
                    "url": entry.get("url"),
                    "headers": headers,
                    "tools": list(entry.get("tools") or []),
                    "internal": True,
                }
            else:
                copy = {
                    key: entry.get(key)
                    for key in ("type", "url", "command", "args", "tools")
                    if entry.get(key) is not None
                }
                if copy:
                    rebuilt[str(name)] = copy
        return rebuilt, key_id

    async def _resume_turn(
        self,
        plan: ResumePlan,
        *,
        pool: Any,
        engine_resolver: Callable[..., Awaitable[Any]] | None = None,
    ) -> TurnHandle:
        """Rebuild a spec from the checkpoint and restart its agent loop.

        The resumed run re-issues *only* the first incomplete step's model call:
        every completed step is supplied as ``message_history`` (including each
        recorded tool result), never replayed as a tool call. That is the
        tool-result reuse guarantee.
        """
        row = plan.turn_row
        snapshot = plan.snapshot
        turn_id = str(row["id"])
        session_id = str(row["session_id"])
        org_id = str(row["organization_id"])
        user_id = str(row.get("user_id") or "") or None
        model = str(snapshot.get("model") or "")
        try:
            engine = await self._resolve_resume_engine(
                model, org_id, pool, engine_resolver
            )
        except Exception as exc:
            raise ResumeRefusalError(
                "engine_unavailable",
                "The model this turn used is no longer available, so it could "
                "not be resumed. Everything answered so far is kept above; send "
                "your message again to continue.",
                partial_text=plan.partial_text,
            ) from exc

        from lucent.db.llm_sessions import LLMSessionRepository

        session_repo = LLMSessionRepository(pool)
        mcp_config, resume_api_key_id = await self._rebuild_resume_mcp_config(
            snapshot,
            pool=pool,
            org_id=org_id,
            user_id=user_id,
            turn_id=turn_id,
        )
        prior_text = plan.partial_text
        persisted_turn_id = turn_id
        recorded = False

        class _ResumedSession:
            """Minimal duck type of ``chat.PersistentChatSession``.

            Defined here (not imported) to keep the module cycle-free: the chat
            router imports this module, so the executor may not import it back.
            """

            def __init__(self) -> None:
                self.session_id = session_id
                self.provider_session_id = None
                self.provider_initialized = False
                self.turn_id = persisted_turn_id
                self.user_message_id = row.get("user_message_id")
                self.previous_messages: list[dict[str, Any]] = []
                self.repo = session_repo

        resumed_session = _ResumedSession()

        async def _record_assistant(text: str) -> None:
            nonlocal recorded
            if recorded:
                return
            content = _combine_resume_text(prior_text, text)
            if not content:
                return
            await session_repo.add_message(
                session_id,
                role="assistant",
                content=content,
                org_id=org_id,
                user_id=user_id,
                turn_id=persisted_turn_id,
                metadata={"resumed": True},
            )
            recorded = True

        async def _persist_partial(text: str) -> None:
            if recorded:
                return
            await _record_assistant(text)

        async def _on_turn_finished() -> None:
            return None

        def _error_payload(exc: BaseException) -> dict[str, Any]:
            return {"type": "error", "error": str(exc)}

        user = {
            "id": user_id or "",
            "organization_id": org_id,
        }
        spec = ChatTurnSpec(
            turn_id=turn_id,
            session=resumed_session,
            user=user,
            pool=pool,
            engine=engine,
            model=model,
            reasoning_effort=snapshot.get("reasoning_effort"),
            system_prompt=str(snapshot.get("system_prompt") or ""),
            # The continuation instruction is the new user prompt; the original
            # prompt and every completed step are in message_history.
            prompt=_RESUME_CONTINUATION_PROMPT,
            mcp_config=mcp_config,
            timeout=int(snapshot.get("timeout") or 600),
            idle_timeout=int(snapshot.get("idle_timeout") or 300),
            provider_session_id=None,
            # Lucent owns the reconstruction; provider-native session state is
            # not trusted across a restart.
            resume=False,
            message_history=plan.message_history,
            hooks=snapshot.get("hooks") or [],
            session_state=snapshot.get("session_state"),
            current_user_text=str(snapshot.get("current_user_text") or ""),
            attachments=snapshot.get("attachments") or [],
            managed_tools=snapshot.get("managed_tools"),
            audit_context={
                **dict(snapshot.get("audit_context") or {}),
                "source": "chat.turn_resume",
                "organization_id": org_id,
                "user_id": user_id,
                "session_id": session_id,
                "turn_id": turn_id,
                "message_id": row.get("user_message_id"),
                "model": model,
                "reasoning_effort": snapshot.get("reasoning_effort"),
                "engine": getattr(engine, "name", None),
                "resumed_step": plan.step_index,
            },
            enable_config_discovery=bool(
                snapshot.get("enable_config_discovery")
            ),
            # No viewer is attached during boot: never prompt for approval
            # (approval-gated turns are refused above).
            approval=None,
            record_assistant=_record_assistant,
            persist_partial=_persist_partial,
            on_turn_finished=_on_turn_finished,
            error_payload=_error_payload,
            request=_request_payload(row),
            resumed=True,
            prior_text=prior_text,
            resume_api_key_id=resume_api_key_id,
        )
        return self._register_handle(
            spec,
            ledger_row=row,
            ledger_enabled=True,
            seed_step_index=plan.step_index,
            seed_last_turn_seq=plan.last_turn_seq,
        )

    async def _finalize_orphan(
        self,
        row: dict[str, Any],
        *,
        pool: Any,
        status: str,
        reason: str,
        notice: str | None = None,
        partial_text: str = "",
    ) -> None:
        """End an unresumable turn deterministically, leaving it renderable.

        Order matters: preserve the partial reply, append the person-facing
        notice as a durable event, then write the terminal status. A failure in
        one step is logged and the rest still run — an orphan must never stay
        ``running`` because of a secondary error.
        """
        from lucent.db.llm_sessions import LLMSessionRepository

        turn_id = str(row["id"])
        session_id = str(row["session_id"])
        org_id = str(row["organization_id"])
        user_id = str(row.get("user_id") or "") or None
        session_repo = LLMSessionRepository(pool)
        ledger = TurnLedgerRepository(pool)

        if partial_text.strip():
            try:
                existing = await session_repo.get_turn_assistant_message(
                    turn_id, org_id, user_id=user_id
                )
                if existing is None:
                    await session_repo.add_message(
                        session_id,
                        role="assistant",
                        content=partial_text,
                        org_id=org_id,
                        user_id=user_id,
                        turn_id=turn_id,
                        metadata={"interrupted": True, "reason": reason},
                    )
            except Exception:
                logger.warning(
                    "Chat turn %s: could not preserve partial text", turn_id,
                    exc_info=True,
                )

        if notice:
            try:
                last_seq = await ledger.max_event_turn_seq(turn_id)
                await session_repo.add_event(
                    session_id,
                    event_type="error",
                    org_id=org_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    turn_seq=last_seq + 1,
                    message_id=row.get("user_message_id"),
                    detail=notice,
                    raw={"type": "error", "error": notice},
                    visible=True,
                )
            except Exception:
                logger.warning(
                    "Chat turn %s: could not persist the interruption notice",
                    turn_id,
                    exc_info=True,
                )

        try:
            await ledger.mark_terminal(
                turn_id, org_id=org_id, status=status, error=reason
            )
        except Exception:
            logger.warning(
                "Chat turn %s: could not write terminal status %s",
                turn_id,
                status,
                exc_info=True,
            )

    # -- shutdown ----------------------------------------------------------

    async def stop(self, *, timeout_seconds: float | None = None) -> None:
        """Gracefully stop live turns, checkpointing each before the container dies.

        Docker's stop timeout for this service is 10s (no ``stop_grace_period``
        in ``docker-compose.yml``), and uvicorn runs lifespan shutdown inside
        it; the default budget here is 8s so ``close_db`` and telemetry still
        get their share. Within the budget each turn's own finalizer runs:
        the event log drains (persisting and checkpointing the last completed
        step), partial text is written as a message, and the turn is marked
        ``interrupted`` — never ``cancelled``, which only the explicit cancel
        route sets.

        A step that cannot finish in time (an engine that ignores cancellation
        or a drain that stalls) is force-finalized: the queued events are
        drained with their own short cap, ``step_index``/``last_turn_seq`` are
        written, partial text is preserved, and the row is marked interrupted.
        The task is then hard-cancelled and not awaited, so shutdown returns
        inside the budget instead of being SIGKILLed mid-write.
        """
        self._stopping = True
        handles = [
            handle
            for handle in list(self._turns.values())
            if handle.task is not None or handle.status not in TERMINAL_TURN_STATUSES
        ]
        if not handles:
            return

        budget = (
            _shutdown_budget_seconds()
            if timeout_seconds is None
            else max(0.0, float(timeout_seconds))
        )
        deadline = monotonic() + budget
        tasks: list[asyncio.Task] = []
        for handle in handles:
            handle.shutdown = True
            if handle.task is not None and not handle.task.done():
                handle.interrupt_engine()
                tasks.append(handle.task)

        if tasks:
            await asyncio.wait(
                tasks, timeout=max(0.0, deadline - monotonic())
            )

        forced: list[str] = []
        for handle in handles:
            if handle.task is not None and handle.task.done():
                continue
            if handle.status in TERMINAL_TURN_STATUSES and handle.task is None:
                continue
            forced.append(handle.turn_id)
            try:
                await self._force_finalize(handle)
            except Exception:
                logger.exception(
                    "Chat turn %s force-finalize failed during shutdown",
                    handle.turn_id,
                )
            if handle.task is not None and not handle.task.done():
                handle.task.cancel()

        if forced:
            logger.warning(
                "Shutdown force-finalized %d chat turn(s) that could not stop "
                "within %.1fs: %s",
                len(forced),
                budget,
                ", ".join(forced),
            )
        else:
            logger.info(
                "Shutdown finalized %d chat turn(s) within %.1fs", len(handles), budget
            )

    async def _force_finalize(self, handle: TurnHandle) -> None:
        """Best-effort finalize for a turn whose own finalizer did not finish."""
        if handle.log is not None and handle.log.ledger_enabled:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(handle.log.drain(), 1.0)
        org_id = str(handle.spec.user["organization_id"])
        ledger = (
            TurnLedgerRepository(handle.spec.pool)
            if handle.log is not None and handle.log.ledger_enabled
            else None
        )
        if ledger is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    ledger.checkpoint_step(
                        handle.turn_id,
                        org_id=org_id,
                        step_index=handle.step_index,
                        last_turn_seq=handle.last_turn_seq,
                    ),
                    1.0,
                )
        partial = handle.partial_text()
        # If the turn's own finalizer already started, it owns partial-text
        # persistence; writing here too could duplicate the assistant message.
        if partial and not handle.finalizing:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(handle.spec.persist_partial(partial), 1.0)
        if ledger is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    ledger.mark_terminal(
                        handle.turn_id,
                        org_id=org_id,
                        status=TURN_INTERRUPTED,
                        error="shutdown_checkpoint_timeout",
                    ),
                    1.0,
                )
        handle.finalizing = True
        handle.status = TURN_INTERRUPTED
        if handle.spec.resume_api_key_id:
            with contextlib.suppress(Exception):
                from lucent.db.api_key import ApiKeyRepository

                await asyncio.wait_for(
                    ApiKeyRepository(handle.spec.pool).revoke_by_id(
                        UUID(str(handle.spec.resume_api_key_id))
                    ),
                    1.0,
                )
        handle.close()
        self._deregister(handle)

    # -- public API -------------------------------------------------------

    def active_turn_count(self, session_id: str | None) -> int:
        """How many user turns are currently executing for this session."""
        if not session_id:
            return 0
        return self._session_counts.get(str(session_id), 0)

    def get(self, turn_id: str) -> TurnHandle | None:
        return self._turns.get(str(turn_id))

    async def submit(self, spec: ChatTurnSpec) -> TurnHandle:
        """Register a turn and start its service-owned asyncio task.

        Concurrency policy: **at most one active turn per session, and a second
        submit is rejected deterministically** with ``TurnAlreadyActiveError``
        (the route maps it to HTTP 409). Re-submitting the *same* persisted user
        message returns the existing handle instead.

        A synchronous per-session reservation closes the race between the
        registry check and the (awaiting) ledger writes: two concurrent submits
        cannot both pass the guard.
        """
        if self._stopping:
            raise TurnExecutionError("Turn executor is shutting down")

        session_id = spec.session.session_id
        reservation = str(session_id) if session_id else None
        if reservation is not None:
            if reservation in self._submitting:
                raise TurnAlreadyActiveError(reservation, "")
            self._submitting.add(reservation)
        try:
            return await self._submit_locked(spec)
        finally:
            if reservation is not None:
                self._submitting.discard(reservation)

    async def _submit_locked(self, spec: ChatTurnSpec) -> TurnHandle:
        session_id = spec.session.session_id
        org_id = str(spec.user["organization_id"])
        user_id = str(spec.user.get("id") or "") or None

        if session_id:
            existing_id = self._by_session.get(str(session_id))
            existing = self._turns.get(existing_id) if existing_id else None
            if existing is not None and not existing.task.done():
                if (
                    spec.session.user_message_id
                    and existing.spec.session.user_message_id
                    == spec.session.user_message_id
                ):
                    return existing
                raise TurnAlreadyActiveError(str(session_id), existing.turn_id)

        ledger_enabled = bool(session_id) and await self._ledger_available(
            spec.pool, org_id
        )
        row: dict[str, Any] | None = None
        if ledger_enabled:
            repo = TurnLedgerRepository(spec.pool)
            try:
                # Durable liveness truth: reject a second turn for a session
                # that a (possibly earlier process) ledger row still marks live.
                active = await repo.get_active_turn(str(session_id), org_id=org_id)
                if active is not None:
                    raise TurnAlreadyActiveError(str(session_id), str(active["id"]))
                # Persist the engine invocation alongside the request metadata:
                # it is the only input a restarted process has to rebuild this
                # turn's spec.
                request_payload = dict(spec.request or {})
                request_payload.setdefault("kind", "chat_turn")
                request_payload.setdefault("engine_snapshot", spec.resume_snapshot())
                row = await repo.create_or_get_turn(
                    turn_id=spec.turn_id,
                    org_id=org_id,
                    session_id=str(session_id),
                    user_id=user_id,
                    user_message_id=spec.session.user_message_id,
                    request=_json_safe(request_payload),
                    engine=getattr(spec.engine, "name", None),
                    model=spec.model,
                    reasoning_effort=spec.reasoning_effort,
                )
            except TurnAlreadyActiveError:
                raise
            except Exception:
                # Invalid UUID (tests), missing table, transient DB error: run
                # the turn without durability rather than failing the request.
                logger.warning(
                    "Could not create llm_turns row for turn %s; continuing "
                    "without durable checkpointing",
                    spec.turn_id,
                    exc_info=True,
                )
                ledger_enabled = False
                row = None

        handle = self._register_handle(
            spec, ledger_row=row, ledger_enabled=ledger_enabled
        )
        logger.info(
            "Chat turn submitted: turn=%s session=%s ledger=%s",
            handle.turn_id,
            session_id or "ephemeral",
            ledger_enabled,
        )
        return handle

    def _register_handle(
        self,
        spec: ChatTurnSpec,
        *,
        ledger_row: dict[str, Any] | None,
        ledger_enabled: bool,
        seed_step_index: int | None = None,
        seed_last_turn_seq: int | None = None,
    ) -> TurnHandle:
        """Create the live handle, seed its checkpoint, and start its task.

        Shared by the submit path and startup reconciliation so a resumed turn
        uses exactly the same registry, concurrency accounting, event writer,
        and finalizer as a fresh one.
        """
        session_id = spec.session.session_id
        handle = TurnHandle(spec)
        if ledger_row is not None:
            handle.last_turn_seq = (
                int(seed_last_turn_seq)
                if seed_last_turn_seq is not None
                else int(ledger_row.get("last_turn_seq") or 0)
            )
            handle.step_index = (
                int(seed_step_index)
                if seed_step_index is not None
                else int(ledger_row.get("step_index") or 0)
            )
            # New turn_seq values continue after the checkpoint so the unique
            # (turn_id, turn_seq) index can never collide across a restart.
            handle._seq = max(handle._seq, handle.last_turn_seq)
        handle.log = TurnEventLog(handle, ledger_enabled=ledger_enabled)

        self._turns[handle.turn_id] = handle
        if session_id:
            self._by_session[str(session_id)] = handle.turn_id
            self._session_counts[str(session_id)] = (
                self._session_counts.get(str(session_id), 0) + 1
            )

        handle.task = asyncio.create_task(
            self._run_turn(handle), name=f"chat-turn:{handle.turn_id}"
        )
        return handle

    def subscribe(self, turn_id: str, after_turn_seq: int = 0) -> TurnSubscription:
        handle = self._turns.get(str(turn_id))
        if handle is None:
            raise TurnNotFoundError(str(turn_id))
        return handle.subscribe(after_turn_seq)

    async def history(
        self,
        turn_id: str,
        *,
        pool: Any,
        org_id: str,
        user_id: str | None = None,
        after_turn_seq: int = 0,
    ) -> list[TurnEvent]:
        """Replay cursor for a turn, live (in-memory) or durable (DB).

        Live turns return the exact payloads that were emitted. A turn that is
        no longer resident is reconstructed from ``llm_session_events`` rows;
        the SSE-facing mapping of those rows belongs to the stream task that
        follows this one.
        """
        handle = self._turns.get(str(turn_id))
        if handle is not None:
            return [r for r in handle._ring if r.turn_seq > after_turn_seq]
        from lucent.db.llm_sessions import LLMSessionRepository

        try:
            rows = await LLMSessionRepository(pool).list_turn_events(
                turn_id,
                org_id=org_id,
                user_id=user_id,
                after_turn_seq=after_turn_seq,
            )
        except Exception:
            # Pre-migration-171 database: no turn_seq column, so no durable
            # cursor exists. The live ring above is the only history.
            logger.warning(
                "Could not read durable events for turn %s (turn_seq absent?)",
                turn_id,
                exc_info=True,
            )
            return []
        return [TurnEvent.from_row(row) for row in rows]

    async def resolve_turn(
        self,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        pool: Any,
        org_id: str,
        user_id: str | None = None,
        include_finished: bool = True,
    ) -> TurnView | None:
        """Resolve the turn a viewer should attach to.

        With ``turn_id`` it resolves that turn; with only ``session_id`` it
        prefers the live/durable active turn and (when ``include_finished``)
        falls back to the most recent turn. A live handle wins over the ledger
        because it carries process-local state (step, cancel flag, task).
        """
        handle: TurnHandle | None = None
        if turn_id:
            handle = self._turns.get(str(turn_id))
        elif session_id:
            registered = self._by_session.get(str(session_id))
            handle = self._turns.get(registered) if registered else None
        if handle is not None:
            # The in-process registry is keyed by turn id alone; the caller's
            # organization still has to match the turn's owner (the route also
            # verifies the conversation belongs to the user).
            handle_org = str(handle.spec.user.get("organization_id") or "")
            if handle_org and handle_org != str(org_id):
                return None
            return TurnView.from_handle(handle)

        repo = TurnLedgerRepository(pool)
        row: dict[str, Any] | None = None
        try:
            if turn_id:
                row = await repo.get_turn(
                    str(turn_id), org_id=org_id, user_id=user_id
                )
            elif session_id:
                row = await repo.get_active_turn(str(session_id), org_id=org_id)
                if row is None and include_finished:
                    row = await repo.get_latest_turn(
                        str(session_id), org_id=org_id
                    )
        except Exception:
            # Pre-migration-171 database or a transient read failure: there is
            # no durable turn to attach to in this process.
            logger.warning(
                "Could not resolve chat turn (session=%s turn=%s)",
                session_id,
                turn_id,
                exc_info=True,
            )
            return None
        return TurnView.from_row(row) if row else None

    async def iter_turn_stream(
        self,
        turn_id: str,
        *,
        pool: Any,
        org_id: str,
        user_id: str | None = None,
        after_turn_seq: int = 0,
    ):
        """Yield a turn's replayed + live events, ending with ``TurnStreamEnd``.

        This is the only code path a viewer uses. It **subscribes** and
        **unsubscribes**; it never touches the turn's own asyncio task. A
        client disconnect closes this generator, whose ``finally`` releases the
        subscriber — the executor keeps running the turn.

        A turn that is no longer resident is replayed from
        ``llm_session_events`` (the durable cursor). If the engine returned its
        answer without streaming a ``message`` event, the persisted assistant
        row is replayed as one, so attaching after completion still renders the
        final reply.
        """
        handle = self._turns.get(str(turn_id))
        subscription: TurnSubscription | None = None
        if handle is not None:
            # Synchronous snapshot: no await between registering and reading
            # the ring, so no event can fall between history and live tail.
            subscription = handle.subscribe(after_turn_seq)

        try:
            if subscription is not None:
                for record in subscription.history:
                    yield record
                while True:
                    record = await subscription.queue.get()
                    if record is None:
                        break
                    yield record
                yield TurnStreamEnd(
                    turn_id=str(handle.turn_id),
                    status=handle.status,
                    partial=handle.status in (TURN_CANCELLED, TURN_INTERRUPTED),
                )
                return

            events = await self.history(
                str(turn_id),
                pool=pool,
                org_id=org_id,
                user_id=user_id,
                after_turn_seq=after_turn_seq,
            )
            for record in events:
                yield record

            row: dict[str, Any] | None = None
            try:
                row = await TurnLedgerRepository(pool).get_turn(
                    str(turn_id), org_id=org_id, user_id=user_id
                )
            except Exception:
                logger.warning(
                    "Could not read terminal status for chat turn %s", turn_id,
                    exc_info=True,
                )
            if row is None:
                raise TurnNotFoundError(str(turn_id))

            status = str(row.get("status") or TURN_INTERRUPTED)
            # No live producer in this process: a still-"running" row is a turn
            # left behind by a stopped process. Report it honestly instead of
            # leaving the viewer waiting for events that will never arrive.
            if status in _ACTIVE_TURN_STATUSES:
                status = TURN_INTERRUPTED

            partial = status in (TURN_CANCELLED, TURN_INTERRUPTED)
            if status == TURN_COMPLETED:
                try:
                    from lucent.db.llm_sessions import LLMSessionRepository

                    session_repo = LLMSessionRepository(pool)
                    # Independent of the cursor: a resumed stream must not add
                    # the final reply twice when the message event is already
                    # behind the client's Last-Event-ID.
                    has_text = await session_repo.turn_has_rendered_text(
                        str(turn_id), org_id, user_id=user_id
                    )
                    message = (
                        None
                        if has_text
                        else await session_repo.get_turn_assistant_message(
                            str(turn_id), org_id, user_id=user_id
                        )
                    )
                except Exception:
                    logger.warning(
                        "Could not read the persisted assistant reply for "
                        "chat turn %s",
                        turn_id,
                        exc_info=True,
                    )
                    message = None
                text = (message or {}).get("content")
                if text:
                    # Same SSE shape the live stream uses for a complete
                    # message; no id because it is not a persisted event row.
                    yield TurnEvent(
                        turn_seq=0,
                        event_type="message",
                        payload={"type": "message", "text": text},
                    )

            yield TurnStreamEnd(
                turn_id=str(turn_id), status=status, partial=partial
            )
        finally:
            if subscription is not None:
                handle.unsubscribe(subscription)

    async def cancel(
        self,
        turn_id: str,
        *,
        pool: Any,
        org_id: str,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Set the durable cancel flag and interrupt the in-flight stream.

        This is the **only** code path in the system that writes
        ``llm_turns.cancel_requested_at``.
        """
        handle = self._turns.get(str(turn_id))
        if not await self._ledger_available(pool, org_id):
            # Rollout safety: before migration 171 there is no durable flag.
            # A live in-process turn can still be interrupted explicitly; a
            # turn that is not resident cannot be cancelled (404).
            if handle is None:
                raise TurnNotFoundError(str(turn_id))
            handle.cancel_requested = True
            handle.interrupt_engine()
            return {
                "id": str(turn_id),
                "status": handle.status,
                "cancel_requested_at": datetime.now(),
            }

        repo = TurnLedgerRepository(pool)
        row = await repo.request_cancel(
            str(turn_id), org_id=org_id, user_id=user_id
        )
        if row is None:
            raise TurnNotFoundError(str(turn_id))
        if handle is not None:
            handle.cancel_requested = True
            handle.interrupt_engine()
        logger.info(
            "Chat turn cancel requested: turn=%s status=%s live=%s",
            turn_id,
            row.get("status"),
            handle is not None,
        )
        return row

    # -- execution --------------------------------------------------------

    async def _run_turn(self, handle: TurnHandle) -> None:
        spec = handle.spec
        org_id = str(spec.user["organization_id"])
        ledger = TurnLedgerRepository(spec.pool) if handle.log.ledger_enabled else None

        terminal = TURN_FAILED
        error_text: str | None = None
        try:
            if ledger is not None:
                await ledger.mark_running(handle.turn_id, org_id=org_id)
            handle.status = TURN_RUNNING
            handle.log.start()
            # A resumed turn has no viewer: an interaction channel would collect
            # approval/question prompts nobody can answer.
            if not handle.resumed:
                self._open_interaction_channel(handle)

            result = await spec.engine.run_session_streaming(
                **handle.engine_kwargs()
            )
            if result:
                # Same finalize path as before: add_message, provider
                # initialized mark, Handoff mirror.
                await spec.record_assistant(result)
                handle.result_recorded = True
                # Preserve today's extra full-result frame (block-streaming
                # engines already emitted their own `message` events; the
                # client relies on this one when the engine streamed nothing).
                # It is a synthesized summary of the transcript message above,
                # not a new streamed event: fan it out, do not re-persist it
                # (today it was never written to llm_session_events).
                handle.emit_payload(
                    {"type": "message", "text": result}, persist=False
                )
            terminal = TURN_COMPLETED
            handle.status = TURN_COMPLETED
        except asyncio.CancelledError:
            # Cooperative interruption. A shutdown cancellation is not a user
            # cancel: the durable flag decides.
            try:
                handle.cancel_requested = handle.cancel_requested or (
                    ledger is not None
                    and await ledger.is_cancel_requested(
                        handle.turn_id, org_id=org_id
                    )
                )
            except Exception:
                pass
            terminal = TURN_CANCELLED if handle.cancel_requested else TURN_INTERRUPTED
            handle.status = terminal
            logger.info(
                "Chat turn %s stopped: %s", handle.turn_id, terminal
            )
        except BaseExceptionGroup as group:  # anyio task-group failures
            error_text = str(group)
            logger.error("Chat turn %s failed: %s", handle.turn_id, group)
            handle.emit_payload(spec.error_payload(group))
        except Exception as exc:
            error_text = str(exc)
            logger.error("Chat turn %s failed: %s", handle.turn_id, exc)
            handle.emit_payload(spec.error_payload(exc))
        finally:
            handle.finalizing = True
            self._close_interaction_channel(handle)
            try:
                # Flush every queued event (including the final frame or the
                # error frame) before the terminal status is written.
                await handle.log.drain()
            except Exception:
                logger.exception(
                    "Chat turn %s event drain failed", handle.turn_id
                )
            if ledger is not None:
                try:
                    # Final checkpoint, independent of whether a step boundary
                    # was the last event. On shutdown this is what lets the
                    # next boot resume from the last durable step instead of
                    # guessing; on completion it is a harmless no-op rewrite.
                    await ledger.checkpoint_step(
                        handle.turn_id,
                        org_id=org_id,
                        step_index=handle.step_index,
                        last_turn_seq=handle.last_turn_seq,
                    )
                except Exception:
                    logger.warning(
                        "Chat turn %s could not write its final checkpoint",
                        handle.turn_id,
                        exc_info=True,
                    )
            # Keep partial text recoverable on every non-result path. The
            # callback is idempotent per turn, so a recorded result wins.
            try:
                partial = handle.partial_text()
                if partial:
                    await spec.persist_partial(partial)
            except Exception:
                logger.warning(
                    "Chat turn %s could not persist partial text",
                    handle.turn_id,
                    exc_info=True,
                )
            if ledger is not None:
                try:
                    await ledger.mark_terminal(
                        handle.turn_id,
                        org_id=org_id,
                        status=terminal,
                        error=error_text,
                    )
                except Exception:
                    logger.warning(
                        "Chat turn %s could not record terminal status %s",
                        handle.turn_id,
                        terminal,
                        exc_info=True,
                    )
            try:
                await spec.on_turn_finished()
            except Exception:
                logger.warning(
                    "Chat turn %s post-turn hook failed",
                    handle.turn_id,
                    exc_info=True,
                )
            # A resumed turn's MCP credential was minted for this run only.
            if spec.resume_api_key_id:
                try:
                    from lucent.db.api_key import ApiKeyRepository

                    await asyncio.wait_for(
                        ApiKeyRepository(spec.pool).revoke_by_id(
                            UUID(str(spec.resume_api_key_id))
                        ),
                        2.0,
                    )
                except Exception:
                    logger.warning(
                        "Chat turn %s could not revoke its resume credential",
                        handle.turn_id,
                        exc_info=True,
                    )
            handle.status = terminal
            handle.close()
            self._deregister(handle)
            # Complete the inbox row this turn came from *after* deregistering:
            # the session must be free before the next row can claim it.
            await self._finish_inbox_row(handle)
            await self._drain_inbox(handle)

    # -- inbox drain ------------------------------------------------------

    async def _finish_inbox_row(self, handle: TurnHandle) -> None:
        """Mark the queue row this turn consumed as complete."""
        inbox_id = getattr(handle.spec, "inbox_id", None)
        if not inbox_id:
            return
        try:
            from lucent.db.session_inbox import SessionInboxRepository

            await SessionInboxRepository(handle.spec.pool).complete(
                inbox_id,
                organization_id=str(handle.spec.user["organization_id"]),
                user_id=str(handle.spec.user.get("id") or "") or None,
            )
        except Exception:
            logger.warning(
                "Chat turn %s could not complete its inbox row %s",
                handle.turn_id,
                inbox_id,
                exc_info=True,
            )

    async def _drain_inbox(self, handle: TurnHandle) -> None:
        """Continue a session whose turn just finished, if it may continue.

        This is the whole autonomy mechanism, and the second half of it: a turn
        that completes asks the session's queue for the oldest unclaimed row and
        hands it to :meth:`drain_session`, which is the same entry point a
        producer uses right after enqueuing. One implementation, so a turn
        finishing and a turn being queued can never disagree about whether, or
        how, the conversation continues.

        No drain happens when: the turn was cancelled or failed (the person or a
        real error owns the next move), the conversation is not in an autonomous
        mode, or the session is being stopped.
        """
        session_id = handle.session_id
        if not session_id or self._stopping:
            return
        if handle.status not in (TURN_COMPLETED, TURN_INTERRUPTED):
            return
        spec = handle.spec
        try:
            await self.drain_session(
                session_id,
                organization_id=str(spec.user["organization_id"]),
                user_id=str(spec.user.get("id") or "") or None,
                pool=spec.pool,
            )
        except Exception:
            logger.warning(
                "Chat turn %s could not drain its session inbox",
                handle.turn_id,
                exc_info=True,
            )

    @staticmethod
    async def _session_approval_mode(
        pool: Any, session_id: str, org_id: str, user_id: str | None
    ) -> str:
        """The conversation's saved tool mode, which also selects autonomy."""
        from lucent.db.llm_sessions import LLMSessionRepository

        session = await LLMSessionRepository(pool).get_session(
            session_id, org_id, user_id=user_id
        )
        metadata = (session or {}).get("metadata") or {}
        return str(metadata.get("tool_approval_mode") or "auto")

    @staticmethod
    async def _load_user(pool: Any, user_id: str | None, org_id: str) -> dict[str, Any] | None:
        """The real user record for an unattended turn.

        A synthesized stub (id + organization_id) is not enough: the turn builder
        composes the identity block, the display name, the role, and the model
        access checks from it. An unattended turn must run as the same principal
        a typed message would, so it loads the row the request would have carried.
        """
        if not user_id:
            return None
        try:
            from uuid import UUID

            from lucent.db.user import UserRepository

            row = await UserRepository(pool).get_by_id(UUID(str(user_id)))
        except Exception:
            logger.warning(
                "Could not load the owner of session input (user=%s)", user_id,
                exc_info=True,
            )
            return None
        if not row:
            return None
        if str(row.get("organization_id") or "") != str(org_id):
            # The session and the user must agree on the tenant before an
            # unattended turn runs at that user's authority.
            logger.warning(
                "Session inbox user %s is not in organization %s", user_id, org_id
            )
            return None
        return row

    async def drain_session(
        self,
        session_id: str,
        *,
        organization_id: str,
        user_id: str | None,
        pool: Any,
    ) -> bool:
        """Start the next queued turn for a session if it is idle.

        Called by a producer that has just enqueued input (a background report)
        as well as after a turn finishes. Returns whether a turn was started.
        Safe to call redundantly: the queue claim is conditional, so two callers
        racing for the same row cannot both start it, and an already-running
        session simply leaves the row pending.
        """
        if self._stopping:
            return False
        session_id = str(session_id)
        org_id = str(organization_id)
        if self._by_session.get(session_id):
            # A turn is already executing; its finish will drain the queue.
            return False
        try:
            from lucent.db.session_inbox import SessionInboxRepository
            from lucent.llm.tool_approval import is_autonomous_mode

            mode = await self._session_approval_mode(pool, session_id, org_id, user_id)
            if not is_autonomous_mode(mode):
                return False
            row = await SessionInboxRepository(pool).next_pending(
                session_id, organization_id=org_id, user_id=user_id
            )
            if row is None:
                return False
            user = await self._load_user(pool, user_id or row.get("user_id"), org_id)
            if user is None:
                return False
            await self._start_inbox_turn(row, user, pool)
            return True
        except Exception:
            logger.warning(
                "Could not drain the session inbox for %s", session_id, exc_info=True
            )
            return False

    async def _start_inbox_turn(
        self, row: dict[str, Any], user: dict[str, Any], pool: Any
    ) -> None:
        """Build and submit a turn for one queued row."""
        from lucent.db.session_inbox import SessionInboxRepository
        from lucent.services.chat_turn_builder import TurnInput, build_turn

        org_id = str(user["organization_id"])
        user_id = str(user.get("id") or "") or None
        session_id = str(row["session_id"])
        inbox = SessionInboxRepository(pool)
        claimed = await inbox.claim(
            row["id"], organization_id=org_id, user_id=user_id
        )
        if claimed is None:
            # Another executor took it; nothing to do.
            return
        metadata = dict(claimed.get("metadata") or {})
        try:
            built = await build_turn(
                user=user,
                pool=pool,
                input=TurnInput(
                    content=str(claimed.get("content") or ""),
                    kind=str(claimed.get("kind") or "system"),
                    source=str(claimed.get("source") or "chat.inbox"),
                    metadata=metadata,
                    inbox_id=str(claimed["id"]),
                    system_event=_transcript_event(metadata),
                ),
                session_id=session_id,
                surface=str(metadata.get("surface") or "chat"),
            )
            # The turn id only exists now, so it is attached after the build.
            # Recovery keys on it: a row whose turn is still live in the ledger
            # must not be reclaimed.
            await inbox.attach_turn(
                claimed["id"],
                turn_id=built.spec.turn_id,
                organization_id=org_id,
                user_id=user_id,
            )
            await self.submit(built.spec)
        except Exception:
            # The input stays queued rather than vanishing: a transient failure
            # (model access, provider outage) should not consume the event.
            logger.warning(
                "Could not start queued chat turn for session %s; row stays pending",
                session_id,
                exc_info=True,
            )
            await inbox.release(claimed["id"], organization_id=org_id, user_id=user_id)

    # -- interaction channel ---------------------------------------------

    def _open_interaction_channel(self, handle: TurnHandle) -> None:
        if not handle.session_id:
            return
        try:
            from lucent.llm.tool_approval import interaction_broker

            interaction_broker.open_channel(
                handle.session_id,
                handle.emit_interaction,
                user_id=str(handle.spec.user["id"]),
            )
            handle.channel_open = True
        except Exception:
            logger.warning(
                "Chat turn %s could not open the interaction channel",
                handle.turn_id,
                exc_info=True,
            )

    def _close_interaction_channel(self, handle: TurnHandle) -> None:
        if not handle.channel_open:
            return
        try:
            from lucent.llm.tool_approval import interaction_broker

            interaction_broker.close_channel(handle.session_id)
        except Exception:
            logger.debug(
                "Chat turn %s interaction channel close failed",
                handle.turn_id,
                exc_info=True,
            )
        finally:
            handle.channel_open = False

    # -- registry ---------------------------------------------------------

    def _deregister(self, handle: TurnHandle) -> None:
        self._turns.pop(handle.turn_id, None)
        session_id = handle.session_id
        if not session_id:
            return
        session_id = str(session_id)
        if self._by_session.get(session_id) == handle.turn_id:
            self._by_session.pop(session_id, None)
        remaining = self._session_counts.get(session_id, 1) - 1
        if remaining > 0:
            self._session_counts[session_id] = remaining
        else:
            self._session_counts.pop(session_id, None)


# Process-wide singleton. The executor must live in the API process: the
# interaction broker and EngineApproval are in-process, and the engines block
# inside that process.
chat_turn_executor = ChatTurnExecutor()


__all__ = [
    "DEFAULT_SHUTDOWN_BUDGET_SECONDS",
    "ChatTurnExecutor",
    "ChatTurnSpec",
    "ResumePlan",
    "ResumeRefusalError",
    "TurnAlreadyActiveError",
    "TurnEvent",
    "TurnEventAnalysis",
    "TurnEventLog",
    "TurnExecutionError",
    "TurnHandle",
    "TurnLedgerRepository",
    "TurnNotFoundError",
    "TurnStreamEnd",
    "TurnSubscription",
    "TurnView",
    "analyze_turn_events",
    "build_resume_plan",
    "chat_turn_executor",
    "normalize_event",
]
