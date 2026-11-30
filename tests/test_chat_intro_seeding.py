"""Exactly-once seeding of the first-chat greeting (integration).

These exercise the durable path on the isolated test database (port 5434),
which applies migration 171 on first connection. They prove the exactly-once
gate under concurrency, the no-backfill rule for existing users, the copy
variant choice, and that a seeded greeting never enters the turn ledger.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import SESSION_COOKIE_NAME, create_session
from lucent.db.llm_sessions import LLMSessionRepository
from lucent.services.chat_intro_message import (
    INTRO_TEXT,
    INTRO_TEXT_WITH_MEMORY,
)
from lucent.services.chat_intro_seed import (
    INTRO_MESSAGE_KIND,
    ensure_first_chat_intro,
)
from lucent.services.chat_turns import TurnLedgerRepository


@pytest_asyncio.fixture
async def web_client(db_pool, test_user):
    token = await create_session(db_pool, test_user["id"])
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: token},
    ) as client:
        yield client


def _intro_rows(messages: list[dict]) -> list[dict]:
    return [
        message
        for message in messages
        if (message.get("metadata") or {}).get("kind") == INTRO_MESSAGE_KIND
    ]


async def _detail(db_pool, user: dict, session_id: str) -> dict:
    return await LLMSessionRepository(db_pool).get_session_detail(
        session_id,
        user["organization_id"],
        user_id=user["id"],
        include_events=False,
    )


async def _scalar(db_pool, sql: str, *params):
    async with db_pool.acquire() as conn:
        return await conn.fetchval(sql, *params)


async def _intro_count(db_pool, user: dict) -> int:
    return await _scalar(
        db_pool,
        """SELECT COUNT(*)
           FROM llm_messages m
           JOIN llm_sessions s ON s.id = m.session_id
           WHERE s.user_id = $1::uuid
             AND m.metadata->>'kind' = $2""",
        user["id"],
        INTRO_MESSAGE_KIND,
    )


async def test_first_load_seeds_exactly_one_intro(db_pool, test_user):
    result = await ensure_first_chat_intro(db_pool, user=test_user)

    assert result["seeded"] is True
    session = result["session"]
    assert session is not None
    assert session["kind"] == "chat"
    assert session["status"] == "active"

    intros = _intro_rows(session["messages"])
    assert len(intros) == 1
    assert len(session["messages"]) == 1, "the opening transcript is just the greeting"
    intro = intros[0]
    assert intro["role"] == "assistant"
    assert intro["content"] == INTRO_TEXT
    assert intro["turn_id"] is None
    assert intro["metadata"]["intro_version"]


async def test_second_load_is_a_noop_returning_the_seeded_message(db_pool, test_user):
    first = await ensure_first_chat_intro(db_pool, user=test_user)
    second = await ensure_first_chat_intro(db_pool, user=test_user)

    assert second["seeded"] is False
    assert second["session"]["id"] == first["session"]["id"]
    assert len(_intro_rows(second["session"]["messages"])) == 1
    assert await _intro_count(db_pool, test_user) == 1


async def test_concurrent_loads_seed_exactly_one_intro(db_pool, test_user):
    results = await asyncio.gather(
        *(ensure_first_chat_intro(db_pool, user=test_user) for _ in range(4))
    )

    session_ids = {result["session"]["id"] for result in results}
    assert len(session_ids) == 1, "every load must resolve to the same session"
    assert sum(1 for result in results if result["seeded"]) == 1

    session = await _detail(db_pool, test_user, next(iter(session_ids)))
    assert len(_intro_rows(session["messages"])) == 1
    assert await _intro_count(db_pool, test_user) == 1
    chat_sessions = await _scalar(
        db_pool,
        "SELECT COUNT(*) FROM llm_sessions WHERE user_id = $1::uuid AND kind = 'chat'",
        test_user["id"],
    )
    assert chat_sessions == 1


async def test_user_with_prior_chat_messages_is_never_seeded(db_pool, test_user):
    repo = LLMSessionRepository(db_pool)
    existing = await repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Existing conversation",
    )
    await repo.add_message(
        str(existing["id"]),
        role="user",
        content="Hello, I have been here before.",
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
    )

    result = await ensure_first_chat_intro(db_pool, user=test_user)

    assert result["seeded"] is False
    assert str(result["session"]["id"]) == str(existing["id"])
    assert _intro_rows(result["session"]["messages"]) == []
    assert await _intro_count(db_pool, test_user) == 0
    assert (
        await _scalar(
            db_pool,
            "SELECT COUNT(*) FROM llm_sessions WHERE user_id = $1::uuid AND kind = 'chat'",
            test_user["id"],
        )
        == 1
    )


async def test_prior_embedded_conversation_is_never_seeded(db_pool, test_user):
    """A user who only used the widget is still not a brand-new chat user."""
    repo = LLMSessionRepository(db_pool)
    embedded = await repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="embedded_chat",
        title="Embedded",
    )
    await repo.add_message(
        str(embedded["id"]),
        role="assistant",
        content="Hello from the widget.",
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
    )

    result = await ensure_first_chat_intro(db_pool, user=test_user)

    assert result["seeded"] is False
    assert str(result["session"]["id"]) == str(embedded["id"])
    assert _intro_rows(result["session"]["messages"]) == []
    assert (
        await _scalar(
            db_pool,
            "SELECT COUNT(*) FROM llm_sessions WHERE user_id = $1::uuid AND kind = 'chat'",
            test_user["id"],
        )
        == 0
    ), "no chat session is created for an existing user"


async def test_seeding_writes_no_turn_ledger_state(db_pool, test_user):
    result = await ensure_first_chat_intro(db_pool, user=test_user)
    session_id = result["session"]["id"]

    assert (
        await _scalar(
            db_pool,
            "SELECT COUNT(*) FROM llm_turns WHERE session_id = $1::uuid",
            session_id,
        )
        == 0
    )
    assert (
        await _scalar(
            db_pool,
            "SELECT COUNT(*) FROM llm_session_events WHERE session_id = $1::uuid",
            session_id,
        )
        == 0
    )

    # No ledger row means reconciliation can never mark the greeting running,
    # interrupted, or resumable; replay has nothing to attach to.
    ledger = TurnLedgerRepository(db_pool)
    assert await ledger.get_active_turn(session_id, org_id=test_user["organization_id"]) is None
    assert await ledger.get_latest_turn(session_id, org_id=test_user["organization_id"]) is None


async def test_refresh_shows_one_intro(db_pool, test_user):
    first = await ensure_first_chat_intro(db_pool, user=test_user)
    session_id = first["session"]["id"]

    for _ in range(3):
        refreshed = await _detail(db_pool, test_user, session_id)
        assert len(_intro_rows(refreshed["messages"])) == 1


async def test_blank_slate_profile_gets_the_first_visit_copy(db_pool, test_user):
    result = await ensure_first_chat_intro(db_pool, user=test_user)

    intros = _intro_rows(result["session"]["messages"])
    assert len(intros) == 1
    assert intros[0]["content"] == INTRO_TEXT


async def test_meaningful_profile_gets_the_returning_copy(db_pool, test_user):
    # Accounts are created with a name + contact stub; real detail is anything
    # else. Replace the stub with something the person actually said.
    async with db_pool.acquire() as conn:
        await conn.execute(
            """UPDATE memories SET content = $1
               WHERE user_id = $2::uuid AND type = 'individual'""",
            "Building Lucent. Prefers concise answers and direct trade-offs.",
            str(test_user["id"]),
        )

    result = await ensure_first_chat_intro(db_pool, user=test_user)

    intros = _intro_rows(result["session"]["messages"])
    assert len(intros) == 1
    assert intros[0]["content"] == INTRO_TEXT_WITH_MEMORY


async def test_first_session_endpoint_returns_the_intro_in_the_initial_payload(
    web_client,
):
    response = await web_client.post("/api/chat/sessions/first")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["seeded"] is True

    session = body["session"]
    intros = _intro_rows(session["messages"])
    assert len(intros) == 1, "the initial payload carries the greeting"
    assert intros[0]["content"] == INTRO_TEXT

    again = await web_client.post("/api/chat/sessions/first")
    assert again.status_code == 200, again.text
    assert again.json()["seeded"] is False
    assert again.json()["session"]["id"] == session["id"]
