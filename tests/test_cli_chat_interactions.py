"""A CLI bearer key can finish an interactive chat turn.

The defect these tests pin down: tool approvals and clarifying questions are
delivered to the waiting turn through the process-local ``interaction_broker``,
and the only route that could resolve one was the browser's session-cookie
route (with CSRF). A ``cli``-scoped bearer key was redirected to login, so any
turn that asked a question dead-ended in the terminal.

The REST route under test is ``POST /api/chat/interactions/{id}/resolve``. It
accepts the same body and calls the same broker function as the browser route;
these tests exercise both callers against the real app, plus the ownership and
liveness refusals. They run against the disposable test database (port 5434)
provided by ``tests/conftest.py``.
"""

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_session,
)
from lucent.cli.commands import chat as chat_command
from lucent.cli.commands.chat import ChatApi
from lucent.cli.config import CliConfig
from lucent.db import ApiKeyRepository, UserRepository
from lucent.llm.tool_approval import interaction_broker


def _bearer(plain_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain_key}"}


@pytest_asyncio.fixture
async def raw_client():
    app = create_app()
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def _mint_key(pool, user, *, prefix="cli"):
    repo = ApiKeyRepository(pool)
    record, plain_key = await repo.create(
        user_id=user["id"],
        organization_id=user["organization_id"],
        name=f"{prefix}:{uuid4().hex[:8]}",
        scopes=["cli"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
    )
    return record, plain_key


@pytest_asyncio.fixture
async def cli_key(db_pool, test_user):
    return await _mint_key(db_pool, test_user)


@pytest_asyncio.fixture
async def other_user(db_pool, test_organization, clean_test_data):
    """A same-org user who owns nothing the test user is waiting on."""
    return await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}other",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}other@test.com",
        display_name=f"{clean_test_data}Other",
        role="member",
    )


@pytest_asyncio.fixture
async def other_cli_key(db_pool, other_user):
    return await _mint_key(db_pool, other_user, prefix="other-cli")


async def _start_approval(user_id):
    """Open a real session channel and park a real approval request on it.

    This is the engine-side call the turn executor makes; the route's job is to
    deliver the answer back to it, so exercising the actual coroutine is the
    read path the web UI depends on (its result is emitted onto the session
    stream).
    """
    session_id = f"cli-resolve-{uuid4().hex}"
    events: list[dict] = []
    interaction_broker.open_channel(session_id, events.append, user_id=str(user_id))
    task = asyncio.create_task(
        interaction_broker.request_approval(
            session_id=session_id,
            tool_name="create_memory",
            tool_input={"title": "from a terminal"},
            timeout_seconds=5,
        )
    )
    for _ in range(500):
        if any(event.get("type") == "tool_approval_request" for event in events):
            break
        await asyncio.sleep(0.01)
    else:
        interaction_broker.close_channel(session_id)
        raise AssertionError("the approval request never reached the channel")
    request_id = next(
        event["request_id"] for event in events if event.get("type") == "tool_approval_request"
    )
    return session_id, request_id, task, events


async def _start_question(user_id):
    session_id = f"cli-answer-{uuid4().hex}"
    events: list[dict] = []
    interaction_broker.open_channel(session_id, events.append, user_id=str(user_id))
    task = asyncio.create_task(
        interaction_broker.ask_questions(
            session_id=session_id,
            questions=[
                {
                    "question": "Which repository should I use?",
                    "header": "Repo",
                    "choices": ["lucent", "elsewhere"],
                    "allow_free_form": True,
                }
            ],
            timeout_seconds=5,
        )
    )
    for _ in range(500):
        if any(event.get("type") == "user_question" for event in events):
            break
        await asyncio.sleep(0.01)
    else:
        interaction_broker.close_channel(session_id)
        raise AssertionError("the user question never reached the channel")
    request_id = next(
        event["request_id"] for event in events if event.get("type") == "user_question"
    )
    return session_id, request_id, task, events


@pytest.mark.asyncio
async def test_cli_bearer_key_resolves_tool_approval(raw_client, cli_key, test_user):
    """A ``cli`` key answers an approval; the waiting turn observes it."""
    _record, plain_key = cli_key
    session_id, request_id, task, events = await _start_approval(test_user["id"])
    try:
        response = await raw_client.post(
            f"/api/chat/interactions/{request_id}/resolve",
            headers=_bearer(plain_key),
            json={"session_id": session_id, "decision": "approve", "remember": True},
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "request_id": request_id,
            "decision": "approve",
            "status": "resolved",
        }

        decision = await asyncio.wait_for(task, timeout=2)
        assert decision.approved is True

        # The browser observes this exact event on the session's SSE stream.
        result = next(event for event in events if event.get("type") == "tool_approval_result")
        assert result["request_id"] == request_id
        assert result["decision"] == "approve"

        # A repeated answer is a clean 404, not a crash.
        repeat = await raw_client.post(
            f"/api/chat/interactions/{request_id}/resolve",
            headers=_bearer(plain_key),
            json={"session_id": session_id, "decision": "approve"},
        )
        assert repeat.status_code == 404, repeat.text
        assert "no longer waiting" in repeat.text
    finally:
        interaction_broker.close_channel(session_id)


@pytest.mark.asyncio
async def test_cli_bearer_key_answers_clarifying_question(raw_client, cli_key, test_user):
    """The routine dead-end: a clarifying question answered from a terminal."""
    _record, plain_key = cli_key
    session_id, request_id, task, events = await _start_question(test_user["id"])
    try:
        response = await raw_client.post(
            f"/api/chat/interactions/{request_id}/resolve",
            headers=_bearer(plain_key),
            json={
                "session_id": session_id,
                "answers": [{"answer": "lucent", "choice": "lucent"}],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "request_id": request_id,
            "answered": True,
            "status": "resolved",
        }

        result = await asyncio.wait_for(task, timeout=2)
        assert result["answered"] is True
        assert result["answers"][0]["answer"] == "lucent"

        emitted = next(event for event in events if event.get("type") == "user_question_result")
        assert emitted["request_id"] == request_id
        assert emitted["answered"] is True
    finally:
        interaction_broker.close_channel(session_id)


@pytest.mark.asyncio
async def test_session_cookie_still_resolves_on_the_browser_route(raw_client, db_pool, test_user):
    """No regression: the session-cookie route keeps working, CSRF included."""
    session_id, request_id, task, events = await _start_approval(test_user["id"])
    token = await create_session(db_pool, test_user["id"])
    csrf = "test-csrf-cli-interactions"
    raw_client.cookies.set(SESSION_COOKIE_NAME, token)
    raw_client.cookies.set(CSRF_COOKIE_NAME, csrf)
    try:
        response = await raw_client.post(
            f"/chat/interactions/{request_id}/resolve",
            headers={"X-CSRF-Token": csrf},
            json={"session_id": session_id, "decision": "deny"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "resolved"

        decision = await asyncio.wait_for(task, timeout=2)
        assert decision.approved is False
        assert any(event.get("type") == "tool_approval_result" for event in events)
    finally:
        interaction_broker.close_channel(session_id)


@pytest.mark.asyncio
async def test_another_users_interaction_is_404(raw_client, other_cli_key, test_user):
    """Ownership: a foreign pending interaction is not found, not forbidden."""
    _record, plain_key = other_cli_key
    session_id, request_id, task, events = await _start_approval(test_user["id"])
    try:
        response = await raw_client.post(
            f"/api/chat/interactions/{request_id}/resolve",
            headers=_bearer(plain_key),
            json={"session_id": session_id, "decision": "approve"},
        )
        assert response.status_code == 404, response.text
        assert "no longer waiting" in response.text

        # The owner's request is untouched: a foreign caller cannot deny it
        # either, and cannot learn that it exists from the response.
        pending = interaction_broker.pending_for_session(session_id)
        assert [item["request_id"] for item in pending] == [request_id]
    finally:
        interaction_broker.close_channel(session_id)
        await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_unknown_interaction_is_404(raw_client, cli_key):
    _record, plain_key = cli_key
    response = await raw_client.post(
        f"/api/chat/interactions/{uuid4()}/resolve",
        headers=_bearer(plain_key),
        json={"decision": "approve"},
    )
    assert response.status_code == 404, response.text
    assert "no longer waiting" in response.text


def test_chat_command_defaults_to_an_answerable_approval_mode(monkeypatch):
    """No ``--tool-approval`` means ``ask`` — a mode the terminal can finish.

    ``auto`` would silently run state-changing tools, and leaving the field
    unset could inherit ``autopilot`` from a previously used browser session.
    """
    captured: dict = {}

    class _FakeRepl:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def run(self):
            return 0

    class _FakeChatApi:
        def __init__(self, _config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

    monkeypatch.setattr(chat_command, "ChatApi", _FakeChatApi)
    monkeypatch.setattr(chat_command, "Repl", _FakeRepl)
    monkeypatch.setattr(chat_command, "resolve_session", lambda *a, **k: "session-1")

    args = argparse.Namespace(
        message=[],
        model=None,
        agent=None,
        session=None,
        new=False,
        tool_approval=None,
        no_color=True,
    )
    assert chat_command.run(args, CliConfig(host="http://testserver")) == 0
    assert captured["tool_approval_mode"] == "ask"


def test_cli_client_posts_to_the_bearer_route():
    """The CLI's resolve call targets ``/api/...``, not the browser route."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["authorization"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"status": "resolved"})

    api = ChatApi(
        CliConfig(host="http://testserver", api_key="hs_test_key"),
        transport=httpx.MockTransport(handler),
    )
    try:
        api.resolve_interaction(
            "request-1",
            session_id="session-1",
            decision="approve",
            remember=True,
        )
    finally:
        api.close()

    assert seen["method"] == "POST"
    assert seen["path"] == "/api/chat/interactions/request-1/resolve"
    assert seen["authorization"] == "Bearer hs_test_key"
    assert seen["body"] == {
        "session_id": "session-1",
        "decision": "approve",
        "remember": True,
        "note": "",
    }


@pytest.mark.asyncio
async def test_cli_key_is_still_rejected_on_secrets(raw_client, cli_key):
    """The new allowlist entry confined itself to the resolve route."""
    _record, plain_key = cli_key
    response = await raw_client.get("/api/secrets", headers=_bearer(plain_key))
    assert response.status_code == 403, response.text
    assert "cli" in response.text
