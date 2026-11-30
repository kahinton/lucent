"""HTTP tests for the chat turn viewer (SSE attach / reconnect).

These exercise the route layer: the session-scoped turn lookup a page uses on
load, and the SSE stream that replays persisted events with ``id:`` cursors and
ends with a terminal frame. The stream never owns the turn — closing it only
unsubscribes — which is proven at the executor boundary in
``test_chat_turn_executor.py``.
"""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, create_session
from lucent.db.llm_sessions import LLMSessionRepository
from lucent.services.chat_turns import (
    TURN_COMPLETED,
    TurnLedgerRepository,
    chat_turn_executor,
)


@pytest_asyncio.fixture
async def web_client(db_pool, test_user):
    token = await create_session(db_pool, test_user["id"])
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={
            SESSION_COOKIE_NAME: token,
            CSRF_COOKIE_NAME: "test-csrf-turn-stream",
        },
    ) as client:
        yield client


def _sse_payloads(body: str) -> list[dict]:
    payloads = []
    for line in body.splitlines():
        if line.startswith("data: "):
            payloads.append(json.loads(line[len("data: "):]))
    return payloads


def _sse_ids(body: str) -> list[int]:
    return [
        int(line[len("id: "):])
        for line in body.splitlines()
        if line.startswith("id: ")
    ]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_stream_replays_a_finished_turn_with_ids_and_terminal(
    web_client, db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=org["id"], user_id=user["id"], kind="chat", title="replay"
    )
    turn_id = str(uuid4())
    message = await repo.add_message(
        str(session["id"]),
        role="user",
        content="what changed?",
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
    )
    ledger = TurnLedgerRepository(db_pool)
    await ledger.create_or_get_turn(
        turn_id=turn_id,
        org_id=str(org["id"]),
        session_id=str(session["id"]),
        user_id=str(user["id"]),
        user_message_id=str(message["id"]),
        request={},
        engine="test",
        model="test-model",
        reasoning_effort=None,
    )
    await ledger.mark_running(turn_id, org_id=str(org["id"]))
    await repo.add_event(
        str(session["id"]),
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
        event_type="tool_call",
        tool_name="search_memories",
        raw={"content": '{"query": "changed"}'},
        turn_seq=1,
    )
    await repo.add_message(
        str(session["id"]),
        role="assistant",
        content="The transport is a viewer now.",
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
    )
    await ledger.mark_terminal(
        turn_id, org_id=str(org["id"]), status=TURN_COMPLETED
    )

    # The lookup a page performs on load/refresh/visibility return.
    lookup = await web_client.get(f"/api/chat/sessions/{session['id']}/turn")
    assert lookup.status_code == 200
    turn = lookup.json()["turn"]
    assert turn["turn_id"] == turn_id
    assert turn["status"] == TURN_COMPLETED
    assert turn["active"] is False

    resp = await web_client.get(
        f"/api/chat/sessions/{session['id']}/stream",
        params={"turn_id": turn_id},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    payloads = _sse_payloads(resp.text)
    types = [payload["type"] for payload in payloads]
    # Persisted tool event, the synthesized final message (the assistant row is
    # the only durable copy of the reply), the terminal frame, then `done`.
    assert types == ["tool_call", "message", "turn_finished", "done"]
    assert payloads[1]["text"] == "The transport is a viewer now."
    assert payloads[2] == {
        "type": "turn_finished",
        "turn_id": turn_id,
        "status": TURN_COMPLETED,
        "partial": False,
    }
    # The persisted event carries its turn_seq as the SSE id; synthesized and
    # terminal frames have none.
    assert _sse_ids(resp.text) == [1]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_last_event_id_resumes_without_duplicates(
    web_client, db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=org["id"], user_id=user["id"], kind="chat", title="resume"
    )
    turn_id = str(uuid4())
    message = await repo.add_message(
        str(session["id"]),
        role="user",
        content="go",
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
    )
    ledger = TurnLedgerRepository(db_pool)
    await ledger.create_or_get_turn(
        turn_id=turn_id,
        org_id=str(org["id"]),
        session_id=str(session["id"]),
        user_id=str(user["id"]),
        user_message_id=str(message["id"]),
        request={},
        engine="test",
        model="test-model",
        reasoning_effort=None,
    )
    await ledger.mark_running(turn_id, org_id=str(org["id"]))
    for seq, text in ((1, "first "), (2, "second")):
        await repo.add_event(
            str(session["id"]),
            org_id=org["id"],
            user_id=user["id"],
            turn_id=turn_id,
            event_type="text_delta",
            raw={"content": text},
            turn_seq=seq,
            visible=False,
        )
    await ledger.mark_terminal(
        turn_id, org_id=str(org["id"]), status=TURN_COMPLETED
    )

    # Browser reconnect: Last-Event-ID wins over the query parameter and
    # replays strictly after it, so the client never re-renders what it has.
    resp = await web_client.get(
        f"/api/chat/sessions/{session['id']}/stream",
        params={"turn_id": turn_id, "after_seq": 0},
        headers={"Last-Event-ID": "1"},
    )
    assert resp.status_code == 200
    payloads = _sse_payloads(resp.text)
    assert [payload["type"] for payload in payloads] == [
        "text_delta",
        "turn_finished",
        "done",
    ]
    assert payloads[0]["text"] == "second"
    assert _sse_ids(resp.text) == [2]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_turn_from_another_session_is_not_viewable(
    web_client, db_pool, test_organization, test_user
):
    org, user = test_organization, test_user
    repo = LLMSessionRepository(db_pool)
    first = await repo.create_session(
        org_id=org["id"], user_id=user["id"], kind="chat", title="one"
    )
    second = await repo.create_session(
        org_id=org["id"], user_id=user["id"], kind="chat", title="two"
    )
    turn_id = str(uuid4())
    message = await repo.add_message(
        str(first["id"]),
        role="user",
        content="hi",
        org_id=org["id"],
        user_id=user["id"],
        turn_id=turn_id,
    )
    ledger = TurnLedgerRepository(db_pool)
    await ledger.create_or_get_turn(
        turn_id=turn_id,
        org_id=str(org["id"]),
        session_id=str(first["id"]),
        user_id=str(user["id"]),
        user_message_id=str(message["id"]),
        request={},
        engine="test",
        model="test-model",
        reasoning_effort=None,
    )
    await ledger.mark_terminal(
        turn_id, org_id=str(org["id"]), status=TURN_COMPLETED
    )

    resp = await web_client.get(
        f"/api/chat/sessions/{second['id']}/stream",
        params={"turn_id": turn_id},
    )
    assert resp.status_code == 404
    # Sanity: the turn id is still registered nowhere in-process (the test
    # inserted a ledger row only).
    assert chat_turn_executor.get(turn_id) is None
