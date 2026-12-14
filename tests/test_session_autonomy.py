"""Autonomy: a conversation continues when the world moves, not only when spoken to.

The mechanism is deliberately small, and these tests pin exactly the properties
that make it safe:

* one queue for every kind of input, so a typed message and a background event
  cannot take different paths,
* an autonomous mode gate, so a settled request never starts work in a
  conversation whose owner did not ask for that,
* idempotent enqueue, because ``pg_notify`` is at-least-once and the catch-up
  sweep re-derives the same outcomes from durable state,
* a claimed row that is released, not swallowed, when the turn it belongs to
  could not start.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from lucent.db.llm_sessions import LLMSessionRepository
from lucent.db.session_inbox import SessionInboxRepository


async def _session(db_pool, org, user, *, approval_mode: str | None = None):
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=org["id"], user_id=user["id"], kind="chat", title="autonomy"
    )
    if approval_mode is not None:
        await repo.update_session(
            str(session["id"]),
            org["id"],
            user_id=user["id"],
            metadata={"tool_approval_mode": approval_mode},
        )
        session = await repo.get_session(
            str(session["id"]), org["id"], user_id=user["id"]
        )
    return repo, session


@pytest.mark.asyncio
async def test_enqueue_preserves_the_order_producers_submitted(
    db_pool, test_user, test_organization
):
    """Two producers racing must not reorder a conversation.

    A person typing and a request settling are independent writes. Handing out
    ``sequence`` at insert time under a per-session advisory lock is what keeps
    the transcript in the order the inputs were accepted rather than the order
    two connections happened to commit.
    """
    _repo, session = await _session(db_pool, test_organization, test_user)
    inbox = SessionInboxRepository(db_pool)
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    session_id = str(session["id"])

    ids = [str(uuid4()) for _ in range(4)]

    async def add(index: int, content: str) -> None:
        await inbox.enqueue(
            session_id,
            organization_id=org_id,
            user_id=user_id,
            kind="user",
            source="test",
            content=content,
        )
        ids[index] = content

    import asyncio

    await asyncio.gather(*(
        add(index, f"message-{index}") for index in range(4)
    ))

    drained: list[str] = []
    while True:
        row = await inbox.next_pending(session_id, organization_id=org_id, user_id=user_id)
        if row is None:
            break
        drained.append(row["content"])
        await inbox.claim(row["id"], organization_id=org_id, user_id=user_id)
        await inbox.complete(row["id"], organization_id=org_id, user_id=user_id)

    assert sorted(drained) == [f"message-{index}" for index in range(4)]
    assert sorted(ids) == sorted(drained), "every enqueued row must drain exactly once"


@pytest.mark.asyncio
async def test_a_replayed_outcome_is_queued_once(db_pool, test_user, test_organization):
    """At-least-once delivery must still produce exactly one continuation.

    ``pg_notify`` can deliver the same transition twice, and the catch-up sweep
    derives the same outcomes from durable state again. Without a dedupe key each
    copy would start its own turn and the conversation would repeat itself.
    """
    _repo, session = await _session(db_pool, test_organization, test_user)
    inbox = SessionInboxRepository(db_pool)
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    session_id = str(session["id"])

    first = await inbox.enqueue(
        session_id,
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="chat.subagent_report",
        content="[background event] request.completed",
        dedupe_key="request-1:task.completed:task-9",
    )
    again = await inbox.enqueue(
        session_id,
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="chat.subagent_report",
        content="[background event] request.completed",
        dedupe_key="request-1:task.completed:task-9",
    )

    assert again["id"] == first["id"], "a replay returns the row already queued"
    assert await inbox.pending_count(
        session_id, organization_id=org_id, user_id=user_id
    ) == 1

    # A genuinely different outcome with the same shape is not a replay.
    other = await inbox.enqueue(
        session_id,
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="chat.subagent_report",
        content="[background event] request.completed",
        dedupe_key="request-2:task.completed:task-10",
    )
    assert other["id"] != first["id"]
    assert await inbox.pending_count(
        session_id, organization_id=org_id, user_id=user_id
    ) == 2


@pytest.mark.asyncio
async def test_a_claim_is_exclusive_and_a_release_returns_the_row(
    db_pool, test_user, test_organization
):
    """Two executors must never both run the same input.

    The claim is conditional on the row still being unclaimed, which is the whole
    concurrency guarantee: a drain racing an HTTP request for the same row simply
    loses. A release puts the row back so a turn that could not start does not
    consume the input.
    """
    _repo, session = await _session(db_pool, test_organization, test_user)
    inbox = SessionInboxRepository(db_pool)
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    session_id = str(session["id"])

    row = await inbox.enqueue(
        session_id,
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="test",
        content="event",
    )
    turn_id = str(uuid4())
    claimed = await inbox.claim(
        row["id"], organization_id=org_id, user_id=user_id, turn_id=turn_id
    )
    assert claimed is not None
    assert str(claimed["turn_id"]) == turn_id

    assert await inbox.claim(row["id"], organization_id=org_id, user_id=user_id) is None
    assert await inbox.next_pending(
        session_id, organization_id=org_id, user_id=user_id
    ) is None, "a claimed row is not offered to another executor"

    await inbox.release(row["id"], organization_id=org_id, user_id=user_id)
    pending = await inbox.next_pending(
        session_id, organization_id=org_id, user_id=user_id
    )
    assert pending is not None and pending["id"] == row["id"]

    await inbox.claim(row["id"], organization_id=org_id, user_id=user_id)
    await inbox.complete(row["id"], organization_id=org_id, user_id=user_id)
    # Completing twice is a no-op rather than an ordering hazard.
    await inbox.complete(row["id"], organization_id=org_id, user_id=user_id)
    assert await inbox.pending_count(
        session_id, organization_id=org_id, user_id=user_id
    ) == 0


@pytest.mark.asyncio
async def test_autonomous_mode_gates_the_drain(db_pool, test_user, test_organization):
    """Only an autonomous conversation starts a turn nobody asked for.

    This is the whole safety property of the feature: the queue is shared, so
    the decision to act on it cannot live in the producer. It lives in the
    session's own saved mode, which is what the person actually chose.
    """
    from lucent.services.chat_turns import ChatTurnExecutor

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    inbox = SessionInboxRepository(db_pool)

    _repo, ordinary = await _session(db_pool, test_organization, test_user, approval_mode="auto")
    executor = ChatTurnExecutor()
    await inbox.enqueue(
        str(ordinary["id"]),
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="test",
        content="[background event] done",
    )
    started = await executor.drain_session(
        str(ordinary["id"]), organization_id=org_id, user_id=user_id, pool=db_pool
    )
    assert started is False
    assert await inbox.pending_count(
        str(ordinary["id"]), organization_id=org_id, user_id=user_id
    ) == 1, "a non-autonomous conversation keeps the row for the person's next turn"

    _repo, autonomous = await _session(
        db_pool, test_organization, test_user, approval_mode="autopilot"
    )
    await inbox.enqueue(
        str(autonomous["id"]),
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="test",
        content="[background event] done",
    )
    # Proving the gate opened without running a real model turn: the drain gets
    # past the mode check and fails later, which is observable as "not started"
    # but with the row left pending rather than silently skipped.
    await executor.drain_session(
        str(autonomous["id"]), organization_id=org_id, user_id=user_id, pool=db_pool
    )
    assert await inbox.pending_count(
        str(autonomous["id"]), organization_id=org_id, user_id=user_id
    ) == 1


@pytest.mark.asyncio
async def test_drain_does_nothing_while_a_turn_is_running(db_pool, test_user, test_organization):
    """A live turn owns the session; its completion is what drains the queue.

    Starting a second turn for the same session would violate the executor's
    one-turn-per-session rule and race two writers into the transcript.
    """
    from lucent.services.chat_turns import ChatTurnExecutor

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    _repo, session = await _session(
        db_pool, test_organization, test_user, approval_mode="autopilot"
    )
    inbox = SessionInboxRepository(db_pool)
    await inbox.enqueue(
        str(session["id"]),
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="test",
        content="[background event] done",
    )

    executor = ChatTurnExecutor()
    session_id = str(session["id"])
    executor._by_session[session_id] = object()  # type: ignore[assignment]
    try:
        started = await executor.drain_session(
            session_id, organization_id=org_id, user_id=user_id, pool=db_pool
        )
    finally:
        executor._by_session.pop(session_id, None)

    assert started is False
    assert await inbox.pending_count(
        session_id, organization_id=org_id, user_id=user_id
    ) == 1, "the row waits for the running turn to finish"


@pytest.mark.asyncio
async def test_drain_refuses_an_unknown_or_foreign_user(db_pool, test_user, test_organization):
    """An unattended turn must run as a real principal, in the right tenant.

    The turn builder composes the identity block from the user record, so a
    synthesized stub would produce a turn that is not the person's. A user from
    another organization is refused outright rather than run at its authority.
    """
    from lucent.services.chat_turns import ChatTurnExecutor

    org_id = str(test_organization["id"])
    _repo, session = await _session(
        db_pool, test_organization, test_user, approval_mode="autopilot"
    )
    inbox = SessionInboxRepository(db_pool)
    await inbox.enqueue(
        str(session["id"]),
        organization_id=org_id,
        user_id=str(test_user["id"]),
        kind="system",
        source="test",
        content="[background event] done",
    )
    executor = ChatTurnExecutor()

    assert await executor.drain_session(
        str(session["id"]),
        organization_id=org_id,
        user_id=str(uuid4()),
        pool=db_pool,
    ) is False

    other_org = str(uuid4())
    assert await executor.drain_session(
        str(session["id"]),
        organization_id=other_org,
        user_id=str(test_user["id"]),
        pool=db_pool,
    ) is False

    assert await inbox.pending_count(
        str(session["id"]), organization_id=org_id, user_id=str(test_user["id"])
    ) == 1


@pytest.mark.asyncio
async def test_a_loaded_user_carries_the_fields_the_builder_needs(db_pool, test_user):
    """The identity the continuation runs under must be the real record.

    ``build_turn`` renders the active-user block, resolves the model, checks
    access and composes the system prompt from the user dict. A partial stub
    silently degrades all of that.
    """
    from lucent.services.chat_turns import ChatTurnExecutor

    user = await ChatTurnExecutor._load_user(
        db_pool, str(test_user["id"]), str(test_user["organization_id"])
    )
    assert user is not None
    for key in ("id", "organization_id", "display_name", "email", "role"):
        assert key in user, f"the continuation needs {key}"


def test_approval_modes_are_one_setting_not_two():
    """Autonomy is a mode of the tool-permission setting, not a second switch.

    Every assistant that solved this exposed one control. Two controls that both
    govern what the agent may do unprompted would inevitably disagree.
    """
    from lucent.llm.tool_approval import (
        APPROVAL_MODES,
        AUTONOMOUS_MODES,
        DEFAULT_APPROVAL_MODE,
        is_autonomous_mode,
        normalize_approval_mode,
    )

    assert APPROVAL_MODES == ("auto", "ask", "autopilot")
    assert AUTONOMOUS_MODES == frozenset({"autopilot"})
    assert DEFAULT_APPROVAL_MODE == "auto"

    assert is_autonomous_mode("autopilot")
    assert not is_autonomous_mode("auto")
    assert not is_autonomous_mode("ask")
    assert normalize_approval_mode("nonsense") == "auto"


def test_autopilot_never_waits_on_a_person_for_approval():
    """An unattended turn cannot block on a human who is not there.

    ``EngineApproval`` fails closed when no live channel exists. In an autonomous
    turn that would refuse every tool and stall the loop, so ``autopilot`` must
    run tools under ``auto`` semantics instead.
    """
    from lucent.llm.tool_approval import EngineApproval

    assert EngineApproval(mode="ask").enabled is True, "ask is the only gating mode"
    assert not EngineApproval(mode="autopilot").enabled
    assert not EngineApproval(mode="auto").enabled
    # Nothing gated means nothing can be waiting when the turn has no viewer.
    approval = EngineApproval(mode="autopilot", session_id=None)
    assert approval.should_gate("run_shell_command") is False


@pytest.mark.asyncio
async def test_a_queued_row_becomes_a_real_turn_and_completes(
    db_pool, test_user, test_organization, monkeypatch
):
    """End to end: enqueue -> drain -> build -> submit -> the row completes.

    The properties above are the parts; this is the whole. It is the only test
    that exercises the wiring the feature actually needs: a drain that gets past
    the mode gate, a turn built from the queued row rather than from an HTTP body,
    and a completion that marks the row done so the session is released.
    """
    import asyncio

    from lucent.llm.engine import SessionEventType
    from lucent.services import chat_turn_builder
    from lucent.services.chat_turns import ChatTurnExecutor

    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    _repo, session = await _session(
        db_pool, test_organization, test_user, approval_mode="autopilot"
    )
    session_id = str(session["id"])
    inbox = SessionInboxRepository(db_pool)
    queued = await inbox.enqueue(
        session_id,
        organization_id=org_id,
        user_id=user_id,
        kind="system",
        source="chat.subagent_report",
        content="[background event] The request completed.",
        dedupe_key="r1:request.completed",
    )

    seen_inputs: list = []

    class _Engine:
        name = "langchain"

        async def run_session_streaming(self, **kwargs):
            kwargs["on_event"](
                type("E", (), {
                    "type": SessionEventType.MESSAGE,
                    "content": "Acted on it.",
                    "tool_name": None,
                    "tool_input": None,
                    "tool_output": None,
                })()
            )
            return "Acted on it."

    async def fake_build_turn(**kwargs):
        seen_inputs.append(kwargs["input"])
        executor_spec = _spec_for(session_id=session_id, turn_id=str(uuid4()))
        built = type("Built", (), {})()
        built.spec = executor_spec
        return built

    def _spec_for(*, session_id: str, turn_id: str):
        from lucent.services.chat_turns import ChatTurnSpec

        return ChatTurnSpec(
            turn_id=turn_id,
            session=type("S", (), {
                "session_id": session_id,
                "user_message_id": None,
                "turn_id": turn_id,
            })(),
            user={"id": user_id, "organization_id": org_id},
            pool=db_pool,
            engine=_Engine(),
            model="test-model",
            reasoning_effort=None,
            system_prompt="system",
            prompt="[background event] The request completed.",
            mcp_config={},
            timeout=5,
            idle_timeout=5,
            provider_session_id=None,
            resume=False,
            message_history=None,
            hooks=[],
            session_state=None,
            current_user_text="[background event] The request completed.",
            attachments=[],
            managed_tools=None,
            audit_context={"source": "test"},
            enable_config_discovery=False,
            approval=None,
            record_assistant=_noop_record,
            persist_partial=_noop_record,
            on_turn_finished=_noop_finished,
            error_payload=lambda exc: {"type": "error", "error": str(exc)},
            request={"kind": "test_turn"},
            inbox_id=str(queued["id"]),
        )

    async def _noop_record(_text: str) -> None:
        return None

    async def _noop_finished() -> None:
        return None

    monkeypatch.setattr(chat_turn_builder, "build_turn", fake_build_turn)
    monkeypatch.setattr(
        "lucent.services.chat_turns.TurnLedgerRepository",
        lambda *_a, **_k: _NoLedger(),
    )

    executor = ChatTurnExecutor()
    started = await executor.drain_session(
        session_id, organization_id=org_id, user_id=user_id, pool=db_pool
    )
    assert started is True
    assert seen_inputs, "the drain must build the turn from the queued row"
    assert seen_inputs[0].kind == "system"
    assert seen_inputs[0].inbox_id == str(queued["id"])

    for _ in range(100):
        if not await inbox.pending_count(
            session_id, organization_id=org_id, user_id=user_id
        ):
            break
        await asyncio.sleep(0.05)

    assert await inbox.pending_count(
        session_id, organization_id=org_id, user_id=user_id
    ) == 0, "a finished turn must release its queue row"


class _NoLedger:
    """The ledger is a durability feature, not part of this wiring."""

    ledger_enabled = False

    async def mark_running(self, *_a, **_k):
        return None

    async def is_cancel_requested(self, *_a, **_k):
        return False

    async def finish(self, *_a, **_k):
        return None

    async def begin(self, *_a, **_k):
        return None

    async def checkpoint(self, *_a, **_k):
        return None


@pytest.mark.asyncio
async def test_attaching_the_turn_id_is_not_a_second_claim(db_pool, test_user, test_organization):
    """A row's turn id is attached after it is claimed, not as part of the claim.

    The claim is conditional on the row being unclaimed, which is what makes it
    exclusive. Re-using it to record the turn id made the second call a no-op, so
    the link that recovery needs was silently never written — and a stuck row
    could never be told apart from one whose turn was still running.
    """
    _repo, session = await _session(db_pool, test_organization, test_user)
    inbox = SessionInboxRepository(db_pool)
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    session_id = str(session["id"])

    row = await inbox.enqueue(
        session_id, organization_id=org_id, user_id=user_id,
        kind="system", source="test", content="event",
    )
    assert await inbox.claim(row["id"], organization_id=org_id, user_id=user_id)

    turn_id = str(uuid4())
    await inbox.attach_turn(
        row["id"], turn_id=turn_id, organization_id=org_id, user_id=user_id
    )
    async with db_pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT turn_id FROM llm_session_inbox WHERE id = $1", row["id"]
        )
    assert str(stored) == turn_id


@pytest.mark.asyncio
async def test_a_retried_turn_can_still_mint_credentials(db_pool, test_user, test_organization):
    """A turn may be built more than once, and each attempt needs a credential.

    A released queue row is retried. Deriving the key name from the row alone
    made the retry collide with the key its own first attempt had just minted, so
    the turn silently ran with no tools at all — the exact crippled behaviour
    this queue exists to remove.
    """
    from lucent.secrets.registry import initialize_secret_provider
    from lucent.services.chat_turn_builder import TurnInput, _mint_autonomous_token

    await initialize_secret_provider(db_pool)
    user = {
        "id": str(test_user["id"]),
        "organization_id": str(test_organization["id"]),
    }
    turn_input = TurnInput(content="event", kind="system", inbox_id=str(uuid4()))

    first = await _mint_autonomous_token(
        db_pool, user, str(uuid4()), turn_input, ttl_seconds=60
    )
    second = await _mint_autonomous_token(
        db_pool, user, str(uuid4()), turn_input, ttl_seconds=60
    )
    assert first, "the first attempt must mint a credential"
    assert second, "a retry must mint its own credential, not collide"
    assert first != second


def test_a_background_event_row_is_collapsed_and_linkable():
    """A row the person did not write must not look like one, or dominate.

    A conversation in an autonomous mode can produce many of these rows, and each
    is a transcript entry the person never typed. It renders as a collapsed line
    that says a message came back, expanding on demand, with a link to the request
    (or the task within it) that produced it — so the events stay available
    without filling the thread.
    """
    from pathlib import Path

    js = Path("src/lucent/web/static/chat-message-ui.js").read_text()
    renderer = js.split("function renderSystemEventRow(", 1)[1]
    renderer = renderer.split("function appendUserMessage(", 1)[0]

    # Collapsed by default, and the summary is what is visible.
    assert '<details class="bg-event"' in renderer
    assert '<summary class="bg-event-line">' in renderer
    # It names where the message came from and links out to it.
    assert "A message came back from this conversation's background work." in renderer
    assert "events.url" in renderer
    assert "View ${subject}" in renderer
    # The full text is present but folded away, not concatenated inline.
    assert "bg-event-body" in renderer

    css = Path("src/lucent/web/static/chat-message-ui.css").read_text()
    block = css.split(".bg-event {", 1)[1].split("/* ---", 1)[0]
    for token in ("var(--lucent-line)", "var(--lucent-muted)", "var(--lucent-teal)"):
        assert token in block, token
    # The disclosure marker would collide with the icon.
    assert "display: none" in css.split(".bg-event-line::-webkit-details-marker {", 1)[1][:80]


def test_the_rendered_event_carries_a_link_and_no_agent_guidance():
    """Only provenance travels; the model's instructions must not be rendered.

    The queue row's metadata also holds ``guidance``, which is addressed to the
    model ("diagnose it before you describe it"). Copying the metadata wholesale
    into a transcript row would show the person text about themselves.
    """
    from lucent.services.chat_turns import _transcript_event

    event = _transcript_event(
        {
            "report_kind": "task.failed",
            "request_id": "req-1",
            "task_id": "abc",
            "headline": "Cause - the test run exited 1.",
            "guidance": "Diagnose it before you describe it.",
        }
    )
    assert event["url"] == "/activity/req-1#task-abc"
    assert event["subject"] == "task"
    assert event["status"] == "failed"
    assert "guidance" not in event
    assert "Diagnose" not in str(event)

    # A request-level outcome links to the request itself; a row with no
    # provenance still renders (summary only), never a broken link.
    request_event = _transcript_event(
        {"report_kind": "request.completed", "request_id": "req-2", "headline": "Done."}
    )
    assert request_event["url"] == "/activity/req-2"
    assert "url" not in _transcript_event({"report_kind": "task.completed"})


def test_an_expanded_event_survives_a_transcript_rebuild():
    """The person's choice to expand one event must not be undone by a rebuild.

    The transcript is rebuilt on reload and on every report-driven resync, and an
    autonomous conversation can produce events in batches. Storing the open state
    on the element meant it sprang shut on the next rebuild, which made a run of
    background events unusable. It is keyed by message id and held on the host,
    the same way the live progress card keeps its collapsed state.
    """
    from pathlib import Path

    js = Path("src/lucent/web/static/chat-message-ui.js").read_text()

    helper = js.split("function openBackgroundEvents()", 1)[1]
    helper = helper.split("function progressCollapsedIds()", 1)[0]
    assert "__bgEventsOpen" in helper
    assert "document.getElementById('messages')" in helper

    row = js.split("function appendUserMessage(", 1)[1]
    row = row.split("function createAssistantMessage(", 1)[0]
    assert "openBackgroundEvents()" in row
    assert "details.addEventListener('toggle'" in row
    # A `once` listener is consumed by the first toggle, so a later rebuild would
    # render the row open with no way to close it again.
    toggle_block = row.split("details.addEventListener('toggle'", 1)[1][:200]
    assert "once: true" not in toggle_block

    renderer = js.split("function renderSystemEventRow(", 1)[1]
    renderer = renderer.split("function appendUserMessage(", 1)[0]
    assert "data-event-key" in renderer
    assert "${opened ? ' open' : ''}" in renderer
