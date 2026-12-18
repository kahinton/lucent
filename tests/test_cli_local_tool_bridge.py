"""A tool executed on the user's machine, requested and awaited by the server.

A chat turn runs inside ``lucent-server``, so no tool in it can read the
person's laptop. ``local_list_directory`` therefore does not list anything
server-side: it emits a ``tool_execution_request`` on the turn's interaction
channel (the same one ``request_approval`` uses), waits on
``interaction_broker``, and the user's client posts the answer to
``POST /api/chat/interactions/{id}/tool-result``.

These tests drive that loop end to end: the event's shape, a posted result
reaching the awaiting tool, the timeout fallback (a clean tool-result string,
not an exception), and every refusal the route must make — duplicate result,
foreign user, unknown id, oversized body. One regression test pins that only
``local_list_directory`` is client-executed, so an ordinary tool can never
ride this bridge by accident.

The broker is process-local and the route runs through the real app; the
database-backed cases use the disposable test database on port 5434.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from mcp.server import MCPServer as FastMCP

from lucent.api.app import create_app
from lucent.db import ApiKeyRepository, UserRepository
from lucent.llm.context import clear_llm_context, set_llm_context
from lucent.llm.tool_approval import interaction_broker
from lucent.services import local_tool_bridge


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
        external_id=f"{clean_test_data}local-other",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}local-other@test.com",
        display_name=f"{clean_test_data}Local Other",
        role="member",
    )


@pytest_asyncio.fixture
async def other_cli_key(db_pool, other_user):
    return await _mint_key(db_pool, other_user, prefix="other-cli")


def _start_local_tool(user_id, *, path="."):
    """Open a real channel and start the real tool handler on it.

    This is exactly the engine-side call the turn makes; the route's job is to
    deliver the client's answer back to the coroutine below.
    """
    session_id = f"local-tool-{uuid4().hex}"
    turn_id = str(uuid4())
    events: list[dict] = []
    interaction_broker.open_channel(session_id, events.append, user_id=str(user_id))
    set_llm_context(session_id=session_id, turn_id=turn_id)
    task = asyncio.create_task(local_tool_bridge.local_list_directory(path=path))
    return session_id, turn_id, task, events


async def _wait_for_event(events, event_type, *, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        found = next((event for event in events if event.get("type") == event_type), None)
        if found is not None:
            return found
        await asyncio.sleep(0.01)
    raise AssertionError(f"{event_type} never reached the channel; saw {events!r}")


async def _cleanup(task, session_id):
    interaction_broker.close_channel(session_id)
    try:
        await asyncio.wait_for(task, timeout=2)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()
    finally:
        clear_llm_context()


@pytest.mark.asyncio
async def test_request_event_carries_interaction_tool_arguments_and_ids(test_user):
    """The model's call reaches the client as one shaped event, not a local run."""
    session_id, turn_id, task, events = _start_local_tool(
        test_user["id"], path="~/Documents"
    )
    try:
        event = await _wait_for_event(events, "tool_execution_request")
        assert event["kind"] == "tool_execution"
        assert event["request_id"], "the client needs an id to answer"
        assert event["tool"] == "local_list_directory"
        assert event["input"] == {"path": "~/Documents"}
        assert event["session_id"] == session_id
        assert event["turn_id"] == turn_id
        # Read-only, so it never renders as a write/execute approval card.
        assert event["risk"] == "read"
        assert event["expires_at"] > event["created_at"]
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_posted_result_reaches_the_waiting_tool(raw_client, cli_key, test_user):
    """A ``cli`` key's result resolves the wait and is labelled as local output."""
    _record, plain_key = cli_key
    session_id, _turn_id, task, events = _start_local_tool(test_user["id"])
    try:
        request = await _wait_for_event(events, "tool_execution_request")

        response = await raw_client.post(
            f"/api/chat/interactions/{request['request_id']}/tool-result",
            headers=_bearer(plain_key),
            json={"result": "Documents\nDownloads\nnotes.txt"},
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"request_id": request["request_id"], "status": "resolved"}

        output = await asyncio.wait_for(task, timeout=2)
        assert "Documents" in output
        assert "notes.txt" in output
        # The model must know which machine this came from.
        assert "user's local machine" in output
        assert '"path": "."' in output

        result_event = next(
            event for event in events if event.get("type") == "tool_execution_result"
        )
        assert result_event["request_id"] == request["request_id"]
        assert result_event["status"] == "completed"
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_client_error_result_is_relayed_verbatim(raw_client, cli_key, test_user):
    """A client-side failure is tool output the model can read, not a 500."""
    _record, plain_key = cli_key
    session_id, _turn_id, task, events = _start_local_tool(test_user["id"])
    try:
        request = await _wait_for_event(events, "tool_execution_request")
        response = await raw_client.post(
            f"/api/chat/interactions/{request['request_id']}/tool-result",
            headers=_bearer(plain_key),
            json={"result": "Error: /root is outside the client's allowed roots"},
        )
        assert response.status_code == 200, response.text

        output = await asyncio.wait_for(task, timeout=2)
        assert "outside the client's allowed roots" in output
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_no_client_connected_returns_clean_tool_result():
    """No channel at all (unattended turn): refuse immediately, do not block."""
    session_id = f"local-tool-{uuid4().hex}"
    set_llm_context(session_id=session_id, turn_id=str(uuid4()))
    try:
        output = await asyncio.wait_for(
            local_tool_bridge.local_list_directory(path="."), timeout=2
        )
        assert "no response from the client" in output.lower()
        assert "did not run on the user's machine" in output
    finally:
        clear_llm_context()


@pytest.mark.asyncio
async def test_timeout_returns_clean_tool_result(monkeypatch, test_user):
    """No client answering yields text for the model, never a hung turn."""
    monkeypatch.setattr(local_tool_bridge, "LOCAL_TOOL_TIMEOUT_SECONDS", 0.25)
    session_id, _turn_id, task, events = _start_local_tool(test_user["id"])
    try:
        await _wait_for_event(events, "tool_execution_request")
        output = await asyncio.wait_for(task, timeout=2)
        assert isinstance(output, str)
        assert "no response from the client" in output.lower()
        assert "did not run on the user's machine" in output

        assert any(
            event.get("type") == "tool_execution_result"
            and event.get("status") == "timed_out"
            for event in events
        )
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_duplicate_result_post_is_404(raw_client, cli_key, test_user):
    """One-shot consumption: the second answer is a clean 404."""
    _record, plain_key = cli_key
    session_id, _turn_id, task, events = _start_local_tool(test_user["id"])
    try:
        request = await _wait_for_event(events, "tool_execution_request")
        url = f"/api/chat/interactions/{request['request_id']}/tool-result"

        first = await raw_client.post(url, headers=_bearer(plain_key), json={"result": "one"})
        assert first.status_code == 200, first.text
        await asyncio.wait_for(task, timeout=2)

        repeat = await raw_client.post(url, headers=_bearer(plain_key), json={"result": "two"})
        assert repeat.status_code == 404, repeat.text
        assert "no longer waiting" in repeat.text
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_foreign_users_result_is_404_and_does_not_consume(
    raw_client, cli_key, other_cli_key, test_user
):
    """Another user's interaction is a 404, indistinguishable from unknown."""
    _record, owner_key = cli_key
    _other_record, other_key = other_cli_key
    session_id, _turn_id, task, events = _start_local_tool(test_user["id"])
    try:
        request = await _wait_for_event(events, "tool_execution_request")
        url = f"/api/chat/interactions/{request['request_id']}/tool-result"

        foreign = await raw_client.post(
            url, headers=_bearer(other_key), json={"result": "not yours"}
        )
        assert foreign.status_code == 404, foreign.text

        # The owner can still answer: the foreign attempt consumed nothing.
        owner = await raw_client.post(
            url, headers=_bearer(owner_key), json={"result": "owner's listing"}
        )
        assert owner.status_code == 200, owner.text
        output = await asyncio.wait_for(task, timeout=2)
        assert "owner's listing" in output

        unknown = await raw_client.post(
            f"/api/chat/interactions/{uuid4()}/tool-result",
            headers=_bearer(owner_key),
            json={"result": "anything"},
        )
        assert unknown.status_code == 404, unknown.text
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_oversized_result_is_413_and_does_not_consume(
    raw_client, cli_key, test_user
):
    """64 KiB is a hard cap; the refusal leaves the wait intact."""
    _record, plain_key = cli_key
    session_id, _turn_id, task, events = _start_local_tool(test_user["id"])
    try:
        request = await _wait_for_event(events, "tool_execution_request")
        url = f"/api/chat/interactions/{request['request_id']}/tool-result"

        too_big = "x" * (local_tool_bridge.MAX_TOOL_RESULT_BYTES + 1)
        response = await raw_client.post(
            url, headers=_bearer(plain_key), json={"result": too_big}
        )
        assert response.status_code == 413, response.text
        assert str(local_tool_bridge.MAX_TOOL_RESULT_BYTES) in response.text

        # Exactly at the cap is accepted, and the earlier refusal consumed
        # nothing, so the turn is still waiting.
        at_cap = "y" * local_tool_bridge.MAX_TOOL_RESULT_BYTES
        accepted = await raw_client.post(url, headers=_bearer(plain_key), json={"result": at_cap})
        assert accepted.status_code == 200, accepted.text
        output = await asyncio.wait_for(task, timeout=2)
        assert len(output) > local_tool_bridge.MAX_TOOL_RESULT_BYTES
    finally:
        await _cleanup(task, session_id)


@pytest.mark.asyncio
async def test_only_local_list_directory_is_client_executed():
    """Regression: an ordinary tool never enters the client bridge."""
    assert local_tool_bridge.is_local_client_tool("local_list_directory")
    assert local_tool_bridge.is_local_client_tool("mcp__lucent__local_list_directory")
    assert not local_tool_bridge.is_local_client_tool("read_user_file")
    assert not local_tool_bridge.is_local_client_tool("list_directory")
    assert not local_tool_bridge.is_local_client_tool("local_list_directory_extra")
    assert not local_tool_bridge.is_local_client_tool(None)

    with pytest.raises(ValueError):
        await local_tool_bridge.request_local_tool_result("read_user_file", {})

    # Registration adds exactly the one tool and leaves the surface otherwise
    # untouched (a second tool registered alongside it stays callable).
    mcp = FastMCP("local-tool-bridge-test")

    async def unrelated_tool(value: str = "x") -> str:
        return f"ran:{value}"

    mcp.tool()(unrelated_tool)
    local_tool_bridge.register_local_client_tools(mcp)
    tools = await mcp.list_tools()
    assert {tool.name for tool in tools} == {"unrelated_tool", "local_list_directory"}

    called = await mcp.call_tool("unrelated_tool", {"value": "y"})
    assert json.dumps(called.model_dump(), default=str).find("ran:y") >= 0
