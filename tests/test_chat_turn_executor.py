"""Tests for the server-owned chat turn executor.

These are integration tests: the isolated test database (port 5434) applies
migration 171 on first connection, so ``llm_turns`` and
``llm_session_events.turn_seq`` exist. That is the same schema the live
database will gain when the rollout task applies it.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from lucent.db.llm_sessions import LLMSessionRepository
from lucent.llm.engine import SessionEvent, SessionEventType
from lucent.services.chat_turns import (
    TURN_CANCELLED,
    TURN_COMPLETED,
    TURN_FAILED,
    ChatTurnSpec,
    TurnAlreadyActiveError,
    TurnStreamEnd,
    chat_turn_executor,
)


class _ScriptedEngine:
    """Emits a fixed event sequence, then optionally blocks or raises."""

    name = "langchain"

    def __init__(
        self,
        events: list[SessionEvent],
        *,
        result: str | None = None,
        block: asyncio.Event | None = None,
        fail: BaseException | None = None,
    ):
        self.events = events
        self.result = result
        self.block = block
        self.fail = fail

    async def run_session_streaming(self, **kwargs):
        on_event = kwargs["on_event"]
        for event in self.events:
            on_event(event)
        if self.fail is not None:
            raise self.fail
        if self.block is not None:
            await self.block.wait()
        return self.result


def _delta(text: str) -> SessionEvent:
    return SessionEvent(type=SessionEventType.MESSAGE_DELTA, content=text)


def _message(text: str) -> SessionEvent:
    return SessionEvent(type=SessionEventType.MESSAGE, content=text)


def _tool_call(name: str, arguments: dict) -> SessionEvent:
    return SessionEvent(
        type=SessionEventType.TOOL_CALL, tool_name=name, tool_input=arguments
    )


def _tool_result(name: str, output: str) -> SessionEvent:
    return SessionEvent(
        type=SessionEventType.TOOL_RESULT, tool_name=name, tool_output=output
    )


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


async def _noop(_text: str) -> None:
    return None


async def _noop_finished() -> None:
    return None


def _error_payload(exc: BaseException) -> dict:
    return {"type": "error", "error": str(exc)}


def _spec(
    chat_session,
    user,
    db_pool,
    engine,
    *,
    record_assistant=_noop,
    persist_partial=_noop,
    on_turn_finished=_noop_finished,
) -> ChatTurnSpec:
    return ChatTurnSpec(
        turn_id=chat_session.turn_id,
        session=chat_session,
        user=user,
        pool=db_pool,
        engine=engine,
        model="test-model",
        reasoning_effort=None,
        system_prompt="system",
        prompt="hello",
        mcp_config={},
        timeout=5,
        idle_timeout=5,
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
        record_assistant=record_assistant,
        persist_partial=persist_partial,
        on_turn_finished=on_turn_finished,
        error_payload=_error_payload,
        request={"kind": "test_turn"},
    )


async def _collect(handle, timeout: float = 5.0) -> list:
    """Subscribe, replay history, then drain live until the sentinel."""
    subscription = handle.subscribe()
    records = list(subscription.history)
    try:
        while True:
            record = await asyncio.wait_for(subscription.queue.get(), timeout)
            if record is None:
                return records
            records.append(record)
    finally:
        handle.unsubscribe(subscription)


async def _stop_all_live_turns():
    for handle in list(chat_turn_executor._turns.values()):
        if handle.task is not None and not handle.task.done():
            handle.task.cancel()
    tasks = [
        h.task for h in list(chat_turn_executor._turns.values()) if h.task is not None
    ]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture(autouse=True)
async def _no_leaked_turns():
    yield
    await _stop_all_live_turns()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_turn_runs_off_request_and_checkpoints_each_step(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    recorded: list[str] = []

    async def record_assistant(text: str) -> None:
        recorded.append(text)
        await repo.add_message(
            str(session["id"]),
            role="assistant",
            content=text,
            org_id=org["id"],
            user_id=user["id"],
            turn_id=turn_id,
        )

    partials: list[str] = []

    async def persist_partial(text: str) -> None:
        partials.append(text)

    engine = _ScriptedEngine(
        [
            _tool_call("search_memories", {"query": "x"}),
            _tool_result("search_memories", '{"memories": []}'),
            _message("streamed answer"),
        ],
        result="final answer",
    )
    spec = _spec(
        chat_session,
        user,
        db_pool,
        engine,
        record_assistant=record_assistant,
        persist_partial=persist_partial,
    )

    handle = await chat_turn_executor.submit(spec)
    # The executor owns the task; it is not the caller's coroutine.
    assert handle.task is not None and handle.task is not asyncio.current_task()

    records = await _collect(handle)
    await asyncio.wait_for(handle.task, 5)

    types = [r.payload["type"] for r in records]
    assert types == ["tool_call", "tool_result", "message", "message"]
    assert records[-1].payload["text"] == "final answer"
    assert recorded == ["final answer"]
    # The streamed text was superseded by the real result; the idempotent
    # fallback must not create a second assistant message.
    assert partials == ["streamed answer"]
    assert handle.status == TURN_COMPLETED

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM llm_turns WHERE id = $1", turn_id)
        events = await conn.fetch(
            "SELECT turn_seq, event_type FROM llm_session_events"
            " WHERE turn_id = $1 ORDER BY turn_seq",
            turn_id,
        )
        messages = await conn.fetch(
            "SELECT role, content FROM llm_messages WHERE session_id = $1"
            " ORDER BY sequence",
            session["id"],
        )

    assert row["status"] == TURN_COMPLETED
    # Two completed steps: the tool_result step and the streamed message step.
    assert row["step_index"] == 2
    # The final synthesized frame is fan-out only, exactly as before this
    # change; the persisted log ends at the streamed message.
    assert row["last_turn_seq"] == 3
    assert [e["turn_seq"] for e in events] == [1, 2, 3]
    assert [e["event_type"] for e in events] == [
        "tool_call",
        "tool_result",
        "message",
    ]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "final answer"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_persist_precedes_subscriber_notification(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    engine = _ScriptedEngine(
        [_tool_result("search_memories", "ok")], result=None
    )
    handle = await chat_turn_executor.submit(
        _spec(chat_session, user, db_pool, engine)
    )

    subscription = handle.subscribe()
    try:
        while True:
            record = await asyncio.wait_for(subscription.queue.get(), 5)
            if record is None:
                break
            # The row must already be durable at notification time.
            async with db_pool.acquire() as conn:
                exists = await conn.fetchval(
                    "SELECT 1 FROM llm_session_events"
                    " WHERE turn_id = $1 AND turn_seq = $2",
                    turn_id,
                    record.turn_seq,
                )
            assert exists == 1
    finally:
        handle.unsubscribe(subscription)
    await asyncio.wait_for(handle.task, 5)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_failure_persists_error_marks_failed_and_keeps_partial(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    partials: list[str] = []

    async def persist_partial(text: str) -> None:
        partials.append(text)

    engine = _ScriptedEngine(
        [_delta("partial text")],
        fail=RuntimeError("model exploded"),
    )
    handle = await chat_turn_executor.submit(
        _spec(chat_session, user, db_pool, engine, persist_partial=persist_partial)
    )
    records = await _collect(handle)
    await asyncio.wait_for(handle.task, 5)

    assert handle.status == TURN_FAILED
    assert [r.payload["type"] for r in records][-1] == "error"
    assert records[-1].payload["error"] == "model exploded"
    assert partials == ["partial text"]

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM llm_turns WHERE id = $1", turn_id)
        error_event = await conn.fetchval(
            "SELECT event_type FROM llm_session_events"
            " WHERE turn_id = $1 AND event_type = 'error'",
            turn_id,
        )
    assert row["status"] == TURN_FAILED
    assert row["error"] == "model exploded"
    assert error_event == "error"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cancel_sets_db_flag_interrupts_and_marks_cancelled(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    partials: list[str] = []

    async def persist_partial(text: str) -> None:
        partials.append(text)

    never = asyncio.Event()
    engine = _ScriptedEngine([_delta("half a thought")], block=never)
    handle = await chat_turn_executor.submit(
        _spec(chat_session, user, db_pool, engine, persist_partial=persist_partial)
    )

    # Wait until the delta is durable, then cancel through the only writer.
    for _ in range(100):
        async with db_pool.acquire() as conn:
            seen = await conn.fetchval(
                "SELECT 1 FROM llm_session_events"
                " WHERE turn_id = $1 AND event_type = 'text_delta'",
                turn_id,
            )
        if seen:
            break
        await asyncio.sleep(0.02)
    assert seen == 1

    row = await chat_turn_executor.cancel(
        turn_id,
        pool=db_pool,
        org_id=str(org["id"]),
        user_id=str(user["id"]),
    )
    assert row["cancel_requested_at"] is not None

    await asyncio.wait_for(handle.task, 5)

    assert handle.status == TURN_CANCELLED
    assert partials == ["half a thought"]
    async with db_pool.acquire() as conn:
        final = await conn.fetchrow(
            "SELECT status, step_index, cancel_requested_at FROM llm_turns"
            " WHERE id = $1",
            turn_id,
        )
    assert final["status"] == TURN_CANCELLED
    # No new step started after the flag was set.
    assert final["step_index"] == 0
    assert final["cancel_requested_at"] is not None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_second_submit_for_same_session_is_rejected(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    never = asyncio.Event()
    first = await chat_turn_executor.submit(
        _spec(
            chat_session,
            user,
            db_pool,
            _ScriptedEngine([], block=never),
        )
    )
    try:
        # A different user message in the same session is a second turn.
        other_turn = str(uuid4())
        other_message = await repo.add_message(
            str(session["id"]),
            role="user",
            content="second",
            org_id=org["id"],
            user_id=user["id"],
            turn_id=other_turn,
        )
        other_session = _chat_session(repo, session, other_message, other_turn)
        with pytest.raises(TurnAlreadyActiveError):
            await chat_turn_executor.submit(
                _spec(
                    other_session,
                    user,
                    db_pool,
                    _ScriptedEngine([], result="x"),
                )
            )
    finally:
        await chat_turn_executor.cancel(
            first.turn_id,
            pool=db_pool,
            org_id=str(org["id"]),
            user_id=str(user["id"]),
        )
        await asyncio.wait_for(first.task, 5)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_client_disconnect_unsubscribes_but_never_cancels_the_turn(
    db_pool, test_organization, test_user
):
    """A viewer abort is a detach, not a cancellation.

    The SSE response generator is the only thing a closed socket tears down.
    Closing it must remove the subscriber and leave the executor's task running
    to completion — the turn is not owned by the connection.
    """
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    recorded: list[str] = []

    async def record_assistant(text: str) -> None:
        recorded.append(text)
        await repo.add_message(
            str(session["id"]),
            role="assistant",
            content=text,
            org_id=org["id"],
            user_id=user["id"],
            turn_id=turn_id,
        )

    release = asyncio.Event()
    engine = _ScriptedEngine(
        [_delta("partial answer")], result="final answer", block=release
    )
    handle = await chat_turn_executor.submit(
        _spec(chat_session, user, db_pool, engine, record_assistant=record_assistant)
    )

    # Open the viewer the way the SSE endpoint does.
    stream = chat_turn_executor.iter_turn_stream(
        turn_id,
        pool=db_pool,
        org_id=str(org["id"]),
        user_id=str(user["id"]),
    )
    first = await asyncio.wait_for(stream.__anext__(), 5)
    assert first.payload["type"] == "text_delta"

    # Client abort mid-stream: close the generator (what Starlette does when
    # the socket drops) and verify only the subscription went away.
    await stream.aclose()
    assert handle._subscribers == set(), "disconnect must unsubscribe the viewer"
    assert not handle.task.done(), "disconnect must not cancel the turn task"

    release.set()
    await asyncio.wait_for(handle.task, 5)
    assert handle.status == TURN_COMPLETED
    assert recorded == ["final answer"]
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status FROM llm_turns WHERE id = $1", turn_id
        )
    assert row["status"] == TURN_COMPLETED


@pytest.mark.asyncio
@pytest.mark.integration
async def test_attach_to_finished_turn_replays_history_and_terminal(
    db_pool, test_organization, test_user
):
    """A turn that already finished still yields its full history + terminal.

    The engine returns its answer without streaming a ``message`` event, so the
    only durable copy of the reply is the assistant row. The replay must include
    it, end with the terminal status, and honour the client cursor.
    """
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)

    async def record_assistant(text: str) -> None:
        await repo.add_message(
            str(session["id"]),
            role="assistant",
            content=text,
            org_id=org["id"],
            user_id=user["id"],
            turn_id=turn_id,
        )

    engine = _ScriptedEngine(
        [_tool_result("search_memories", "ok")], result="the final reply"
    )
    handle = await chat_turn_executor.submit(
        _spec(chat_session, user, db_pool, engine, record_assistant=record_assistant)
    )
    await asyncio.wait_for(handle.task, 5)
    # Terminal turns are deregistered: every frame comes from the durable log.
    assert chat_turn_executor.get(turn_id) is None

    items = []
    async for item in chat_turn_executor.iter_turn_stream(
        turn_id,
        pool=db_pool,
        org_id=str(org["id"]),
        user_id=str(user["id"]),
    ):
        items.append(item)

    events = [item for item in items if not isinstance(item, TurnStreamEnd)]
    end = items[-1]
    assert isinstance(end, TurnStreamEnd)
    assert end.status == TURN_COMPLETED
    assert [event.turn_seq for event in events] == [1, 0]
    assert [event.payload["type"] for event in events] == [
        "tool_result",
        "message",
    ]
    # The synthesized final message is the persisted assistant row.
    assert events[-1].payload["text"] == "the final reply"
    assert events[-1].turn_seq == 0, "a synthesized frame is not a cursor"

    # Cursor support: replaying after seq 1 skips the tool result.
    tail = []
    async for item in chat_turn_executor.iter_turn_stream(
        turn_id,
        pool=db_pool,
        org_id=str(org["id"]),
        user_id=str(user["id"]),
        after_turn_seq=1,
    ):
        tail.append(item)
    tail_events = [item for item in tail if not isinstance(item, TurnStreamEnd)]
    assert [event.payload["type"] for event in tail_events] == ["message"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_history_replays_from_ledger_after_deregistration(
    db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)
    engine = _ScriptedEngine(
        [_delta("a"), _message("b")], result=None
    )
    handle = await chat_turn_executor.submit(
        _spec(chat_session, user, db_pool, engine)
    )
    await _collect(handle)
    await asyncio.wait_for(handle.task, 5)

    # The handle is deregistered once terminal, so history must come from the
    # durable event log.
    history = await chat_turn_executor.history(
        turn_id,
        pool=db_pool,
        org_id=str(org["id"]),
        user_id=str(user["id"]),
    )
    assert [r.turn_seq for r in history] == [1, 2]
    assert [r.payload["type"] for r in history] == ["text_delta", "message"]

    tail = await chat_turn_executor.history(
        turn_id,
        pool=db_pool,
        org_id=str(org["id"]),
        after_turn_seq=1,
    )
    assert [r.turn_seq for r in tail] == [2]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_ledger_absent_degrades_to_in_memory():
    """Rollout safety: no llm_turns (pre-171) must not fail a turn.

    Simulated with a session whose repo is absent and an invalid session id so
    the ledger row cannot be created; the turn still runs and fans out.
    """
    from lucent.api.routers.chat import PersistentChatSession

    chat_session = PersistentChatSession(
        session_id="not-a-uuid-and-no-repo",
        provider_session_id=None,
        provider_initialized=False,
        turn_id=str(uuid4()),
        user_message_id=None,
        previous_messages=[],
        repo=None,
    )
    engine = _ScriptedEngine([_message("hello")], result=None)
    handle = await chat_turn_executor.submit(
        _spec(
            chat_session,
            {"id": "11111111-1111-1111-1111-111111111111",
             "organization_id": "22222222-2222-2222-2222-222222222222"},
            object(),
            engine,
        )
    )
    # No pool/ledger: _ledger_available fails closed to in-memory mode.
    records = await _collect(handle)
    await asyncio.wait_for(handle.task, 5)
    assert [r.payload["type"] for r in records] == ["message"]
    assert handle.log is not None and handle.log.ledger_enabled is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_concurrent_submits_cannot_both_pass_the_guard(
    db_pool, test_organization, test_user
):
    """The synchronous per-session reservation closes the submit race."""
    org, user = test_organization, test_user
    repo, session, message, turn_id = await _make_session(db_pool, org, user)
    chat_session = _chat_session(repo, session, message, turn_id)

    other_turn = str(uuid4())
    other_message = await repo.add_message(
        str(session["id"]),
        role="user",
        content="concurrent",
        org_id=org["id"],
        user_id=user["id"],
        turn_id=other_turn,
    )
    other_session = _chat_session(repo, session, other_message, other_turn)

    never = asyncio.Event()
    first_task = asyncio.create_task(
        chat_turn_executor.submit(
            _spec(chat_session, user, db_pool, _ScriptedEngine([], block=never))
        )
    )
    # Let the first coroutine take its reservation (it suspends on the ledger
    # probe before registering the handle).
    await asyncio.sleep(0)
    try:
        with pytest.raises(TurnAlreadyActiveError):
            await chat_turn_executor.submit(
                _spec(
                    other_session,
                    user,
                    db_pool,
                    _ScriptedEngine([], result="x"),
                )
            )
    finally:
        handle = await first_task
        await chat_turn_executor.cancel(
            handle.turn_id,
            pool=db_pool,
            org_id=str(org["id"]),
            user_id=str(user["id"]),
        )
        await asyncio.wait_for(handle.task, 5)
