"""Tests for chat-turn restart reconciliation and graceful shutdown.

These are integration tests against the isolated test database (port 5434),
which applies migration 171 on first connection. They seed an *inconsistent*
state on purpose — a ``llm_turns`` row left ``running`` by a process that no
longer exists — and assert the deterministic outcome of the boot reconciler:

* a resumable checkpoint resumes at the first incomplete step and reuses every
  recorded tool result without emitting the tool call again;
* missing, gapped, or in-flight checkpoints are finalized as ``interrupted``,
  with partial assistant text preserved as a message;
* after reconciliation no turn is left in a generating-looking state;
* graceful shutdown checkpoints the last completed step inside its budget and
  force-finalizes a step that cannot finish in time.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

import pytest

from lucent.db.llm_sessions import LLMSessionRepository
from lucent.services.chat_turns import (
    TURN_COMPLETED,
    TURN_INTERRUPTED,
    ChatTurnExecutor,
    ChatTurnSpec,
    ResumeRefusalError,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class _RecordingEngine:
    """Records its kwargs, emits a fixed event sequence, returns a result.

    ``tool_runs`` counts tool-call events the engine emitted. On resume the
    recorded tool call must come from history, not from the engine, so this
    stays zero — the second half of the reuse guarantee.
    """

    name = "langchain"

    def __init__(self, events=(), result: str | None = None):
        self.events = list(events)
        self.result = result
        self.calls: list[dict] = []
        self.tool_runs = 0

    async def run_session_streaming(self, **kwargs):
        self.calls.append(kwargs)
        on_event = kwargs["on_event"]
        from lucent.llm.engine import SessionEventType

        for event in self.events:
            if event.type is SessionEventType.TOOL_CALL:
                self.tool_runs += 1
            on_event(event)
        return self.result


class _StubbornEngine:
    """Emits one event, then ignores the first cancellation (shutdown timeout)."""

    name = "langchain"

    def __init__(self, event):
        self.event = event
        self.cancels = 0

    async def run_session_streaming(self, **kwargs):
        kwargs["on_event"](self.event)
        while True:
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                # First cancellation: refuse to stop, forcing the executor to
                # fall back to its bounded force-finalize path. Second one: obey,
                # so the test process can exit.
                self.cancels += 1
                if self.cancels >= 2:
                    raise


def _event(event_type: str, **raw):
    from lucent.llm.engine import SessionEvent, SessionEventType

    mapping = {
        "text_delta": SessionEventType.MESSAGE_DELTA,
        "message": SessionEventType.MESSAGE,
        "tool_call": SessionEventType.TOOL_CALL,
        "tool_result": SessionEventType.TOOL_RESULT,
    }
    kwargs = {"type": mapping[event_type]}
    if event_type == "text_delta":
        kwargs["content"] = raw.get("text", "")
    elif event_type == "message":
        kwargs["content"] = raw.get("text", "")
    elif event_type == "tool_call":
        kwargs["tool_name"] = raw.get("tool")
        kwargs["tool_input"] = raw.get("input", {})
    elif event_type == "tool_result":
        kwargs["tool_name"] = raw.get("tool")
        kwargs["tool_output"] = raw.get("output", "")
    return SessionEvent(**kwargs)


async def _make_session(db_pool, org, user, *, content: str = "hello"):
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=org["id"], user_id=user["id"], kind="chat", title="t"
    )
    turn_id = str(uuid4())
    message = await repo.add_message(
        str(session["id"]),
        role="user",
        content=content,
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
    )
    return repo, session, message, turn_id


async def _seed_row(
    db_pool,
    *,
    turn_id: str,
    org,
    user,
    session,
    message,
    status: str = "running",
    step_index: int = 0,
    last_turn_seq: int = 0,
    snapshot: dict | None = None,
    tool_approval_mode: str = "auto",
    cancel_requested: bool = False,
):
    request = {"kind": "chat_turn", "tool_approval_mode": tool_approval_mode}
    if snapshot is not None:
        request["engine_snapshot"] = snapshot
    async with db_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO llm_turns (
                   id, organization_id, session_id, user_id, user_message_id,
                   status, step_index, last_turn_seq, request, engine, model,
                   reasoning_effort, started_at, cancel_requested_at
               ) VALUES (
                   $1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11,
                   $12, NOW(), $13
               )""",
            turn_id,
            org["id"],
            session["id"],
            user["id"],
            message["id"],
            status,
            step_index,
            last_turn_seq,
            json.dumps(request),
            "langchain",
            "test-model",
            None,
            datetime.now(timezone.utc) if cancel_requested else None,
        )


def _snapshot(**overrides):
    snapshot = {
        "engine": "langchain",
        "model": "test-model",
        "reasoning_effort": None,
        "system_prompt": "system",
        "prompt": "hello",
        "mcp_config": {},
        "timeout": 30,
        "idle_timeout": 30,
        "hooks": [],
        "session_state": None,
        "current_user_text": "hello",
        "attachments": [],
        "managed_tools": None,
        "enable_config_discovery": False,
    }
    snapshot.update(overrides)
    return snapshot


async def _seed_event(repo, session, org, user, turn_id, seq, event_type, **kw):
    await repo.add_event(
        str(session["id"]),
        event_type=event_type,
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
        turn_seq=seq,
        tool_name=kw.get("tool"),
        tool_input=kw.get("input"),
        tool_output=kw.get("output"),
        detail=kw.get("detail"),
        raw=kw.get("raw", {}),
        visible=True,
    )


async def _ledger_row(db_pool, turn_id):
    async with db_pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM llm_turns WHERE id = $1", turn_id
        )


async def _events(db_pool, turn_id):
    async with db_pool.acquire() as conn:
        return await conn.fetch(
            "SELECT turn_seq, event_type, tool_name, detail"
            " FROM llm_session_events WHERE turn_id = $1 ORDER BY turn_seq",
            turn_id,
        )


async def _messages(db_pool, session_id):
    async with db_pool.acquire() as conn:
        return await conn.fetch(
            "SELECT role, content FROM llm_messages WHERE session_id = $1"
            " ORDER BY sequence",
            session_id,
        )


def _resolver(engine):
    calls: list[tuple] = []

    async def resolver(model, org_id, pool):
        calls.append((model, org_id, pool))
        return engine

    resolver.calls = calls
    return resolver


async def _wait_terminal(executor, db_pool, turn_id, timeout: float = 5.0):
    """Wait for a reconciled turn to finish, however fast it finalizes.

    The handle can deregister before the first poll (the scripted engine is
    instant), so fall back to polling the durable terminal status.
    """
    handle = executor.get(turn_id)
    if handle is not None and handle.task is not None:
        await asyncio.wait_for(handle.task, timeout)
        return handle
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        row = await _ledger_row(db_pool, turn_id)
        if row is not None and row["status"] not in ("queued", "running"):
            return None
        await asyncio.sleep(0.01)
    raise AssertionError(f"turn {turn_id} did not finish in {timeout}s")


def _spec(executor_session, user, db_pool, engine, *, turn_id=None) -> ChatTurnSpec:
    async def _noop(_text: str) -> None:
        return None

    async def _noop_finished() -> None:
        return None

    return ChatTurnSpec(
        turn_id=turn_id or executor_session.turn_id,
        session=executor_session,
        user=user,
        pool=db_pool,
        engine=engine,
        model="test-model",
        reasoning_effort=None,
        system_prompt="system",
        prompt="hello",
        mcp_config={},
        timeout=30,
        idle_timeout=30,
        provider_session_id=None,
        resume=False,
        message_history=None,
        hooks=[],
        session_state=None,
        current_user_text="hello",
        attachments=[],
        managed_tools=None,
        audit_context={"source": "test"},
        enable_config_discovery=False,
        approval=None,
        record_assistant=_noop,
        persist_partial=_noop,
        on_turn_finished=_noop_finished,
        error_payload=lambda exc: {"type": "error", "error": str(exc)},
        request={"kind": "chat_turn"},
    )


def _chat_session(repo, session, message, turn_id):
    from lucent.api.routers.chat import PersistentChatSession

    return PersistentChatSession(
        session_id=str(session["id"]),
        provider_session_id=None,
        provider_initialized=False,
        turn_id=turn_id,
        user_message_id=str(message["id"]),
        previous_messages=[],
        repo=repo,
    )


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_resume_replays_recorded_tool_result_without_emitting_it_again(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)

    # Durably recorded history: one completed tool step, then a completed
    # streamed message (two closed steps). The process died afterwards.
    await _seed_event(
        repo, session, org, user, turn_id, 1, "tool_call",
        tool="search_memories", input={"query": "x"},
    )
    await _seed_event(
        repo, session, org, user, turn_id, 2, "tool_result",
        tool="search_memories", output='{"memories": []}',
    )
    await _seed_event(
        repo, session, org, user, turn_id, 3, "text_delta", raw={"content": "partial answer"},
    )
    await _seed_event(
        repo, session, org, user, turn_id, 4, "message", raw={"content": "partial answer"},
    )
    await _seed_row(
        db_pool, turn_id=turn_id, org=org, user=user, session=session,
        message=message, step_index=2, last_turn_seq=4, snapshot=_snapshot(),
    )

    engine = _RecordingEngine(
        [_event("message", text="continued answer")], result="continued answer"
    )
    resolver = _resolver(engine)
    executor = ChatTurnExecutor()

    summary = await executor.reconcile_on_startup(db_pool, engine_resolver=resolver)
    assert summary["resumed"] == 1

    await _wait_terminal(executor, db_pool, turn_id)
    assert (await _ledger_row(db_pool, turn_id))["status"] == TURN_COMPLETED

    # The resumed model call saw the recorded tool result as history and was
    # never asked to run the tool again.
    assert len(engine.calls) == 1
    kwargs = engine.calls[0]
    assert kwargs["resume"] is False
    assert kwargs["provider_session_id"] is None
    assert kwargs["approval"] is None
    history = kwargs["message_history"]
    assert history[0] == {"role": "user", "content": "hello"}
    joined = "\n".join(entry["content"] for entry in history)
    assert "already executed" in joined
    assert '{"memories": []}' in joined

    # Reuse guarantee, asserted on durable state: exactly one tool_call row,
    # and the resumed engine did not emit a tool call at all.
    rows = await _events(db_pool, turn_id)
    assert [r["turn_seq"] for r in rows] == [1, 2, 3, 4, 5]
    assert [r["event_type"] for r in rows].count("tool_call") == 1
    assert engine.tool_runs == 0

    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == TURN_COMPLETED
    # Step numbering continued after the replayed steps (2 + the new message).
    assert row["step_index"] == 3
    assert row["last_turn_seq"] == 5

    messages = await _messages(db_pool, session["id"])
    assert [m["role"] for m in messages] == ["user", "assistant"]
    # Nothing from before the restart vanished, and the new text follows it.
    assert messages[1]["content"] == "partial answer\n\ncontinued answer"

    # The turn is not left generating-looking.
    assert executor.get(turn_id) is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_missing_checkpoint_is_interrupted_and_keeps_partial_text(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    await _seed_event(
        repo, session, org, user, turn_id, 1, "text_delta",
        raw={"content": "half of an answer"},
    )
    await _seed_row(
        db_pool, turn_id=turn_id, org=org, user=user, session=session,
        message=message, step_index=0, last_turn_seq=1, snapshot=None,
    )

    engine = _RecordingEngine([], result=None)
    resolver = _resolver(engine)
    executor = ChatTurnExecutor()

    summary = await executor.reconcile_on_startup(db_pool, engine_resolver=resolver)
    assert summary["interrupted"] == 1
    assert resolver.calls == []  # never resumed

    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == TURN_INTERRUPTED
    assert row["error"] == "no_checkpoint"

    messages = await _messages(db_pool, session["id"])
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "half of an answer"

    rows = await _events(db_pool, turn_id)
    assert [r["turn_seq"] for r in rows] == [1, 2]
    assert rows[1]["event_type"] == "error"
    assert "could not be resumed" in (rows[1]["detail"] or "")


@pytest.mark.asyncio
@pytest.mark.integration
async def test_event_log_gap_is_not_resumed(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    await _seed_event(
        repo, session, org, user, turn_id, 1, "tool_result",
        tool="probe", output="ok",
    )
    # seq 2 is missing: a lost event could hide a tool result.
    await _seed_event(
        repo, session, org, user, turn_id, 3, "message", raw={"content": "answer"},
    )
    await _seed_row(
        db_pool, turn_id=turn_id, org=org, user=user, session=session,
        message=message, step_index=2, last_turn_seq=3, snapshot=_snapshot(),
    )

    executor = ChatTurnExecutor()
    engine = _RecordingEngine([], result=None)
    summary = await executor.reconcile_on_startup(
        db_pool, engine_resolver=_resolver(engine)
    )
    assert summary["interrupted"] == 1

    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == TURN_INTERRUPTED
    assert row["error"] == "event_log_gap"
    assert engine.calls == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_in_flight_tool_call_is_the_non_resumable_case(
    db_pool, test_organization, test_user
):
    """A tool call with no recorded result can never be replayed safely."""
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    await _seed_event(
        repo, session, org, user, turn_id, 1, "tool_call",
        tool="run_sandbox_command", input={"cmd": "rm -rf build"},
    )
    await _seed_row(
        db_pool, turn_id=turn_id, org=org, user=user, session=session,
        message=message, step_index=0, last_turn_seq=1, snapshot=_snapshot(),
    )

    executor = ChatTurnExecutor()
    engine = _RecordingEngine([], result=None)
    summary = await executor.reconcile_on_startup(
        db_pool, engine_resolver=_resolver(engine)
    )
    assert summary["interrupted"] == 1
    assert engine.calls == []

    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == TURN_INTERRUPTED
    assert row["error"] == "tool_call_in_flight"

    rows = await _events(db_pool, turn_id)
    notice = rows[-1]["detail"] or ""
    assert "run_sandbox_command" in notice
    assert "may have partially completed" in notice


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cancelled_while_down_is_finalized_cancelled(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    await _seed_event(
        repo, session, org, user, turn_id, 1, "message", raw={"content": "answer"},
    )
    await _seed_row(
        db_pool, turn_id=turn_id, org=org, user=user, session=session,
        message=message, step_index=1, last_turn_seq=1, snapshot=_snapshot(),
        cancel_requested=True,
    )
    executor = ChatTurnExecutor()
    engine = _RecordingEngine([], result=None)
    summary = await executor.reconcile_on_startup(
        db_pool, engine_resolver=_resolver(engine)
    )
    assert summary["cancelled"] == 1
    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == "cancelled"
    assert engine.calls == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_reconciliation_is_idempotent(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    await _seed_row(
        db_pool, turn_id=turn_id, org=org, user=user, session=session,
        message=message, snapshot=None,
    )
    executor = ChatTurnExecutor()
    first = await executor.reconcile_on_startup(
        db_pool, engine_resolver=_resolver(_RecordingEngine([], None))
    )
    second = await executor.reconcile_on_startup(
        db_pool, engine_resolver=_resolver(_RecordingEngine([], None))
    )
    assert first["scanned"] == 1
    assert second["scanned"] == 0
    assert second["resumed"] == 0

    rows = await _events(db_pool, turn_id)
    assert len(rows) == 1  # one notice, not two


@pytest.mark.asyncio
@pytest.mark.integration
async def test_submitted_turn_snapshot_is_what_a_restart_resumes(
    db_pool, test_organization, test_user
):
    """End-to-end: the snapshot the normal submit path writes is resumable.

    Simulates an abrupt process death (task cancelled, row left ``running`` by
    hand) and lets a *fresh* executor boot-reconcile the real snapshot, rather
    than a hand-built one. This closes the gap between ``resume_snapshot()``
    and ``build_resume_plan()``.
    """
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)

    blocker = asyncio.Event()

    class _BlockingEngine(_RecordingEngine):
        async def run_session_streaming(self, **kwargs):
            self.calls.append(kwargs)
            kwargs["on_event"](_event("tool_result", tool="probe", output="ok"))
            await blocker.wait()
            return None

    first = ChatTurnExecutor()
    await first.submit(
        _spec(chat_session, user, db_pool, _BlockingEngine())
    )
    deadline = monotonic() + 5
    while monotonic() < deadline:
        row = await _ledger_row(db_pool, turn_id)
        if row["step_index"] == 1:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("turn never checkpointed its first step")

    # The submit path persisted a resumable snapshot.
    request = row["request"] if isinstance(row["request"], dict) else json.loads(row["request"])
    snapshot = request.get("engine_snapshot")
    assert isinstance(snapshot, dict)
    assert snapshot["prompt"] == "hello"
    assert snapshot["system_prompt"] == "system"
    assert snapshot["model"] == "test-model"

    # Abrupt death: cancel the task, then restore the row a crash would leave.
    handle = first.get(turn_id)
    handle.task.cancel()
    await asyncio.gather(handle.task, return_exceptions=True)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """UPDATE llm_turns SET status = 'running', completed_at = NULL,
                   error = NULL, cancel_requested_at = NULL WHERE id = $1""",
            turn_id,
        )

    # New process.
    second = ChatTurnExecutor()
    engine = _RecordingEngine(
        [_event("message", text="resumed answer")], result="resumed answer"
    )
    summary = await second.reconcile_on_startup(
        db_pool, engine_resolver=_resolver(engine)
    )
    assert summary["resumed"] == 1
    await _wait_terminal(second, db_pool, turn_id)

    final = await _ledger_row(db_pool, turn_id)
    assert final["status"] == TURN_COMPLETED
    assert final["step_index"] == 2
    assert engine.tool_runs == 0
    joined = "\n".join(e["content"] for e in engine.calls[0]["message_history"])
    assert "probe" in joined and "ok" in joined


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_shutdown_checkpoints_last_step_and_marks_interrupted(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    executor = ChatTurnExecutor()

    blocker = asyncio.Event()
    engine = _RecordingEngine([_event("tool_result", tool="probe", output="ok")])
    engine.result = None

    class _BlockingEngine(_RecordingEngine):
        async def run_session_streaming(self, **kwargs):
            self.calls.append(kwargs)
            kwargs["on_event"](_event("tool_result", tool="probe", output="ok"))
            await blocker.wait()
            return None

    await executor.submit(
        _spec(chat_session, user, db_pool, _BlockingEngine())
    )
    # Wait until the completed step is durable (the checkpoint we must keep).
    deadline = monotonic() + 5
    while monotonic() < deadline:
        row = await _ledger_row(db_pool, turn_id)
        if row["step_index"] == 1 and row["last_turn_seq"] == 1:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("turn never checkpointed its first step")

    started = monotonic()
    await executor.stop(timeout_seconds=3)
    elapsed = monotonic() - started
    assert elapsed < 3.5
    blocker.set()

    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == TURN_INTERRUPTED
    assert row["step_index"] == 1
    assert row["last_turn_seq"] == 1
    assert executor.get(turn_id) is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_shutdown_force_finalizes_a_step_that_cannot_finish(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    executor = ChatTurnExecutor()
    engine = _StubbornEngine(_event("tool_result", tool="probe", output="ok"))

    await executor.submit(_spec(chat_session, user, db_pool, engine))
    deadline = monotonic() + 5
    while monotonic() < deadline:
        row = await _ledger_row(db_pool, turn_id)
        if row["step_index"] == 1:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("turn never checkpointed its first step")

    started = monotonic()
    await executor.stop(timeout_seconds=0.3)
    elapsed = monotonic() - started
    # Bounded by the force-finalize caps, not the engine's refusal to stop.
    assert elapsed < 5.0

    row = await _ledger_row(db_pool, turn_id)
    assert row["status"] == TURN_INTERRUPTED
    assert row["step_index"] == 1
    assert row["last_turn_seq"] == 1
    assert executor.get(turn_id) is None
    assert engine.cancels >= 1


# ---------------------------------------------------------------------------
# Credential handling across a restart
# ---------------------------------------------------------------------------


def test_resume_snapshot_never_persists_the_mcp_bearer_token():
    """The live MCP config embeds the person's session token; the durable copy must not."""
    token = "super-secret-session-token-abc123"
    chat = type("_Chat", (), {"turn_id": "turn-1"})()
    spec = _spec(chat, {"organization_id": "org-1"}, None, _RecordingEngine())
    spec.mcp_config = {
        "memory-server": {
            "type": "http",
            "url": "http://mcp",
            "headers": {
                "Authorization": f"Bearer {token}",
                "X-Lucent-LLM-Turn-Id": "turn-1",
            },
            "tools": ["search_memories"],
            "internal": True,
        }
    }
    snapshot = spec.resume_snapshot()

    assert token not in json.dumps(snapshot)
    entry = snapshot["mcp_config"]["memory-server"]
    assert entry["had_auth"] is True
    assert "Authorization" not in entry["headers"]
    # Non-secret routing headers survive, so the resumed MCP call keeps lineage.
    assert entry["headers"]["X-Lucent-LLM-Turn-Id"] == "turn-1"
    assert entry["internal"] is True


@pytest.mark.asyncio
async def test_resume_refuses_an_external_server_it_cannot_reauthenticate():
    executor = ChatTurnExecutor()
    snapshot = {
        "timeout": 60,
        "mcp_config": {
            "mcp-external": {
                "type": "http",
                "url": "https://example.test/mcp",
                "headers": {},
                "had_auth": True,
                "tools": ["*"],
            }
        },
    }
    with pytest.raises(ResumeRefusalError) as refused:
        await executor._rebuild_resume_mcp_config(
            snapshot, pool=None, org_id="o", user_id="u", turn_id="t"
        )
    assert refused.value.reason == "external_mcp_credential"


@pytest.mark.asyncio
async def test_internal_server_without_auth_resumes_without_credentials():
    executor = ChatTurnExecutor()
    config, key_id = await executor._rebuild_resume_mcp_config(
        {
            "mcp_config": {
                "memory-server": {
                    "type": "http",
                    "url": "http://mcp",
                    "headers": {"X-Lucent-LLM-Turn-Id": "t"},
                    "tools": ["search_memories"],
                    "internal": True,
                    "had_auth": False,
                }
            }
        },
        pool=None,
        org_id="o",
        user_id="u",
        turn_id="t",
    )
    assert key_id is None
    server = config["memory-server"]
    assert "Authorization" not in server["headers"]
    assert server["internal"] is True
