"""Tests for proactive Lucent handoff user interactions."""

import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from mcp.server import MCPServer as FastMCP

from lucent.api.app import create_app
from lucent.api.deps import CurrentUser, get_current_user
from lucent.auth import set_current_user
from lucent.auth_providers import (
    CSRF_COOKIE_NAME,
    CSRF_FIELD_NAME,
    SESSION_COOKIE_NAME,
    create_session,
)
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.definitions import DefinitionRepository
from lucent.db.requests import RequestRepository
from lucent.db.schedules import ScheduleRepository
from lucent.db.user_interactions import UserInteractionRepository
from lucent.api.routers.schedules import _workflow_interaction_references
from lucent.llm.context import clear_llm_context, set_llm_context
from lucent.tools.requests import register_request_tools


@pytest_asyncio.fixture
async def interaction_prefix(db_pool):
    test_id = str(uuid4())[:8]
    prefix = f"test_interactions_{test_id}_"
    yield prefix
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM schedule_runs WHERE schedule_id IN "
            "(SELECT id FROM schedules WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM task_events WHERE task_id IN "
            "(SELECT id FROM tasks WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM tasks WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM requests WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM schedules WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM api_keys WHERE user_id IN "
            "(SELECT id FROM users WHERE external_id LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM agent_skills WHERE agent_id IN "
            "(SELECT id FROM agent_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1))",
            f"{prefix}%",
        )
        await conn.execute(
            "DELETE FROM agent_definitions WHERE organization_id IN "
            "(SELECT id FROM organizations WHERE name LIKE $1)",
            f"{prefix}%",
        )
        await conn.execute("DELETE FROM users WHERE external_id LIKE $1", f"{prefix}%")
        await conn.execute("DELETE FROM organizations WHERE name LIKE $1", f"{prefix}%")


@pytest_asyncio.fixture
async def interaction_user(db_pool, interaction_prefix):
    org = await OrganizationRepository(db_pool).create(name=f"{interaction_prefix}org")
    user = await UserRepository(db_pool).create(
        external_id=f"{interaction_prefix}user",
        provider="local",
        organization_id=org["id"],
        email=f"{interaction_prefix}user@test.com",
        display_name=f"{interaction_prefix}User",
    )
    return user


@pytest_asyncio.fixture
async def api_client(db_pool, interaction_user):
    app = create_app()
    fake_user = CurrentUser(
        id=interaction_user["id"],
        organization_id=interaction_user["organization_id"],
        role=interaction_user.get("role", "member"),
        email=interaction_user.get("email"),
        display_name=interaction_user.get("display_name"),
        auth_method="api_key",
        api_key_scopes=["daemon-tasks"],
    )

    async def override_get_current_user():
        return fake_user

    app.dependency_overrides[get_current_user] = override_get_current_user
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def web_client(db_pool, interaction_user):
    session_token = await create_session(db_pool, interaction_user["id"])
    csrf_token = "test-csrf-inbox-token"
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={
            SESSION_COOKIE_NAME: session_token,
            CSRF_COOKIE_NAME: csrf_token,
        },
    ) as client:
        client._csrf_token = csrf_token  # type: ignore[attr-defined]
        yield client


def _csrf_data(client: httpx.AsyncClient, extra: dict | None = None) -> dict:
    data = {CSRF_FIELD_NAME: client._csrf_token}  # type: ignore[attr-defined]
    if extra:
        data.update(extra)
    return data


async def _call_mcp_tool(mcp: FastMCP, tool_name: str, args: dict | None = None):
    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


class _FakeHandoffChatEngine:
    name = "langchain"

    def __init__(self, seen: dict | None = None):
        self.seen = seen if seen is not None else {}

    async def run_session_streaming(self, **kwargs):
        from lucent.llm.engine import SessionEvent, SessionEventType

        self.seen.update(kwargs)
        kwargs["on_event"](
            SessionEvent(
                type=SessionEventType.MESSAGE,
                content="A breathable light outfit with a thin evening layer is enough.",
            )
        )
        return "A breathable light outfit with a thin evening layer is enough."


async def _allow_model_access(*_args):
    return True


class _StreamedButNoReturnEngine:
    """Reproduces a turn that answers and then reports failure.

    The LangChain loop emits each complete model message as it goes and returns
    the joined text only if it reaches the end. A tool-round limit, an idle
    timeout, or an engine error after the model already spoke leaves the person
    having watched an answer arrive with nothing to return — and, until the
    streamed-text fallback existed, no persisted assistant message either.
    """

    name = "langchain"

    async def run_session_streaming(self, **kwargs):
        from lucent.llm.engine import SessionEvent, SessionEventType

        kwargs["on_event"](
            SessionEvent(
                type=SessionEventType.MESSAGE,
                content="Wear a light layer for the evening.",
            )
        )
        return None


def test_workflow_interaction_references_use_activity_request_links():
    workflow_id = str(uuid4())
    run_id = str(uuid4())
    request_id = str(uuid4())

    refs = _workflow_interaction_references(
        action={"references": []},
        sched={"id": workflow_id, "title": "Weekly digest"},
        run={"id": run_id},
        req={"id": request_id, "title": "Weekly digest activity"},
    )

    refs_by_type = {ref["reference_type"]: ref for ref in refs}
    assert refs_by_type["workflow"]["url"] == f"/workflows/{workflow_id}"
    assert refs_by_type["request"]["url"] == f"/activity/{request_id}"
    assert refs_by_type["schedule_run"].get("url") is None
    assert refs_by_type["schedule_run"]["metadata"]["request_id"] == request_id


@pytest.mark.asyncio
async def test_send_handoff_mcp_tool_creates_handoff(db_pool, interaction_user):
    mcp = FastMCP("test-handoffs")
    register_request_tools(mcp)
    set_current_user(
        {
            "id": interaction_user["id"],
            "organization_id": interaction_user["organization_id"],
            "role": "member",
            "display_name": interaction_user.get("display_name"),
            "email": interaction_user.get("email"),
        }
    )
    try:
        created = await _call_mcp_tool(
            mcp,
            "send_handoff",
            {
                "title": "Weather outfit recommendation",
                "body": "It will rain this afternoon; take a light rain jacket.",
                "requires_response": False,
                "dedupe_key": "weather-outfit:test",
            },
        )
    finally:
        set_current_user(None)

    assert created["title"] == "Weather outfit recommendation"
    assert created["interaction_type"] == "handoff"
    assert created["requires_response"] is False
    assert created["url"].startswith("/handoffs/")

    repo = UserInteractionRepository(db_pool)
    detail = await repo.get_interaction(
        created["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert detail is not None
    assert detail["title"] == "Weather outfit recommendation"
    assert detail["messages"][0]["body"] == (
        "It will rain this afternoon; take a light rain jacket."
    )


@pytest.mark.asyncio
async def test_send_handoff_refuses_unscoped_daemon_default_target(
    db_pool,
    interaction_user,
):
    mcp = FastMCP("test-handoffs-daemon-guard")
    register_request_tools(mcp)
    daemon_user_id = str(uuid4())
    set_current_user(
        {
            "id": daemon_user_id,
            "organization_id": interaction_user["organization_id"],
            "role": "daemon",
            "display_name": "Lucent Daemon",
            "external_id": "daemon-service",
        }
    )
    try:
        result = await _call_mcp_tool(
            mcp,
            "send_handoff",
            {
                "title": "Hidden daemon handoff",
                "body": "This should not be created for the daemon user.",
            },
        )
    finally:
        set_current_user(None)

    assert "error" in result
    assert "user-scoped MCP key" in result["error"]
    async with db_pool.acquire() as conn:
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM user_interactions WHERE title = $1",
            "Hidden daemon handoff",
        )
    assert count == 0


@pytest.mark.asyncio
async def test_send_handoff_mcp_tool_adds_task_request_workflow_context(
    db_pool,
    interaction_user,
):
    schedule = await ScheduleRepository(db_pool).create_schedule(
        title="Daily weather outfit recommendation",
        org_id=str(interaction_user["organization_id"]),
        schedule_type="manual",
        description="Send the daily outfit handoff.",
        agent_type="code",
        created_by=str(interaction_user["id"]),
    )
    request_repo = RequestRepository(db_pool)
    req = await request_repo.create_request(
        title="[Scheduled] Daily weather outfit recommendation",
        org_id=str(interaction_user["organization_id"]),
        source="schedule",
        created_by=str(interaction_user["id"]),
    )
    task = await request_repo.create_task(
        str(req["id"]),
        "Daily weather outfit recommendation",
        str(interaction_user["organization_id"]),
        agent_type="code",
        model="gpt-5.5",
        reasoning_effort="low",
        requesting_user_id=str(interaction_user["id"]),
    )
    async with db_pool.acquire() as conn:
        schedule_run_id = await conn.fetchval(
            """INSERT INTO schedule_runs (schedule_id, request_id, status)
               VALUES ($1::uuid, $2::uuid, 'completed')
               RETURNING id::text""",
            str(schedule["id"]),
            str(req["id"]),
        )

    mcp = FastMCP("test-handoff-lineage")
    register_request_tools(mcp)
    set_current_user(
        {
            "id": interaction_user["id"],
            "organization_id": interaction_user["organization_id"],
            "role": "member",
            "display_name": interaction_user.get("display_name"),
            "email": interaction_user.get("email"),
        }
    )
    set_llm_context(request_id=str(req["id"]), task_id=str(task["id"]))
    try:
        created = await _call_mcp_tool(
            mcp,
            "send_handoff",
            {
                "title": "Weather outfit recommendation",
                "body": "Wear layers today.",
                "references": [
                    {
                        "reference_type": "url",
                        "label": "Forecast API",
                        "url": "https://example.test/forecast",
                    }
                ],
            },
        )
    finally:
        clear_llm_context()
        set_current_user(None)

    repo = UserInteractionRepository(db_pool)
    detail = await repo.get_interaction(
        created["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    refs_by_type = {ref["reference_type"]: ref for ref in detail["references"]}
    assert set(refs_by_type) >= {"workflow", "schedule_run", "request", "task", "url"}
    assert str(refs_by_type["workflow"]["reference_id"]) == str(schedule["id"])
    assert refs_by_type["workflow"]["url"] == f"/workflows/{schedule['id']}"
    assert str(refs_by_type["request"]["reference_id"]) == str(req["id"])
    assert refs_by_type["request"]["url"] == f"/activity/{req['id']}"
    assert str(refs_by_type["task"]["reference_id"]) == str(task["id"])
    assert refs_by_type["task"]["url"] == f"/activity/{req['id']}#task-{task['id']}"
    assert refs_by_type["task"]["metadata"]["model"] == "gpt-5.5"
    assert refs_by_type["task"]["metadata"]["reasoning_effort"] == "low"
    assert str(refs_by_type["schedule_run"]["reference_id"]) == schedule_run_id


@pytest.mark.asyncio
async def test_send_handoff_sanitizes_unknown_reference_types(db_pool, interaction_user):
    mcp = FastMCP("test-handoff-reference-sanitizer")
    register_request_tools(mcp)
    set_current_user(
        {
            "id": interaction_user["id"],
            "organization_id": interaction_user["organization_id"],
            "role": "member",
            "display_name": interaction_user.get("display_name"),
            "email": interaction_user.get("email"),
        }
    )
    try:
        created = await _call_mcp_tool(
            mcp,
            "send_handoff",
            {
                "title": "Weather reference sanitizer",
                "body": "Wear sunglasses and light layers.",
                "references": [
                    {
                        "reference_type": "source",
                        "label": "Open-Meteo",
                        "url": "https://api.open-meteo.com/",
                    }
                ],
            },
        )
    finally:
        set_current_user(None)

    repo = UserInteractionRepository(db_pool)
    detail = await repo.get_interaction(
        created["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    reference = detail["references"][0]
    assert reference["reference_type"] == "other"
    assert reference["metadata"]["original_reference_type"] == "source"


@pytest.mark.asyncio
async def test_fetch_open_meteo_forecast_tool_returns_weather_data(
    interaction_user,
    monkeypatch,
):
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"current": {"temperature_2m": 62.0}}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, params=None):
            captured["url"] = url
            captured["params"] = params
            return FakeResponse()

    monkeypatch.setattr("lucent.tools.requests.httpx.AsyncClient", FakeAsyncClient)

    mcp = FastMCP("test-open-meteo-tool")
    register_request_tools(mcp)
    set_current_user(
        {
            "id": interaction_user["id"],
            "organization_id": interaction_user["organization_id"],
            "role": "member",
            "display_name": interaction_user.get("display_name"),
            "email": interaction_user.get("email"),
        }
    )
    try:
        result = await _call_mcp_tool(
            mcp,
            "fetch_open_meteo_forecast",
            {"latitude": 42.5681, "longitude": -83.3827},
        )
    finally:
        set_current_user(None)

    assert result["provider"] == "open-meteo"
    assert result["data"]["current"]["temperature_2m"] == 62.0
    assert captured["url"] == "https://api.open-meteo.com/v1/forecast"
    assert captured["params"]["latitude"] == 42.5681
    assert captured["params"]["longitude"] == -83.3827
    assert "uv_index" in captured["params"]["hourly"]


@pytest.mark.asyncio
async def test_repository_dedupe_reply_and_resolve(db_pool, interaction_user):
    repo = UserInteractionRepository(db_pool)

    created = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Clarify Detroit goal next step",
        body="I found two plausible next steps and need your preference.",
        interaction_type="clarification",
        requires_response=True,
        response_prompt="Should Lucent focus on docs or implementation first?",
        references=[
            {
                "reference_type": "url",
                "label": "Planning note",
                "url": "https://example.test/planning",
            }
        ],
        dedupe_key="clarify:detroit:next-step",
    )

    assert created["status"] == "waiting_on_user"
    assert created["requires_response"] is True
    assert created["reference_count"] == 1
    assert len(created["messages"]) == 1
    assert await repo.count_attention_needed(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
    ) == 1

    duplicate = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Clarify Detroit goal next step again",
        body="This should not create a duplicate handoff.",
        interaction_type="clarification",
        requires_response=True,
        dedupe_key="clarify:detroit:next-step",
    )

    assert duplicate["id"] == created["id"]
    assert duplicate["deduplicated"] is True
    assert duplicate["message_count"] == 1

    replied = await repo.add_message(
        interaction_id=created["id"],
        org_id=interaction_user["organization_id"],
        sender_type="user",
        sender_user_id=interaction_user["id"],
        body="Implementation first, docs second.",
    )

    assert replied["status"] == "responded"
    assert replied["first_response_at"] is not None
    assert replied["messages"][-1]["body"] == "Implementation first, docs second."
    assert await repo.count_attention_needed(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
    ) == 0

    resolved = await repo.resolve_interaction(
        interaction_id=created["id"],
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        note="Daemon consumed the answer.",
    )

    assert resolved is not None
    assert resolved["status"] == "resolved"
    active = await repo.list_interactions(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert all(str(item["id"]) != str(created["id"]) for item in active["items"])


@pytest.mark.asyncio
async def test_handoff_api_create_list_reply(api_client, interaction_user):
    create_resp = await api_client.post(
        "/api/handoffs",
        json={
            "title": "Review workflow result",
            "body": "The workflow produced a data summary for you.",
            "interaction_type": "workflow_output",
            "requires_response": True,
            "response_prompt": "Do you want Lucent to turn this into a request?",
            "references": [
                {
                    "reference_type": "url",
                    "label": "Summary artifact",
                    "url": "https://example.test/summary",
                }
            ],
            "dedupe_key": "workflow-output:test",
        },
    )

    assert create_resp.status_code == 200
    created = create_resp.json()
    assert created["status"] == "waiting_on_user"
    assert created["references"][0]["label"] == "Summary artifact"

    list_resp = await api_client.get("/api/handoffs")
    assert list_resp.status_code == 200
    assert any(item["id"] == created["id"] for item in list_resp.json()["items"])

    reply_resp = await api_client.post(
        f"/api/handoffs/{created['id']}/reply",
        json={"body": "Yes, make a request from it."},
    )

    assert reply_resp.status_code == 200
    replied = reply_resp.json()
    assert replied["status"] == "responded"
    assert replied["messages"][-1]["sender_type"] == "user"
    assert replied["messages"][-1]["body"] == "Yes, make a request from it."

    old_api_resp = await api_client.get("/api/user-interactions")
    assert old_api_resp.status_code == 404


@pytest.mark.asyncio
async def test_handoffs_web_list_detail_and_reply(web_client, db_pool, interaction_user):
    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Which source should I use?",
        body="I found two memory candidates and need your call.",
        interaction_type="clarification",
        requires_response=True,
        response_prompt="Pick A or B.",
        references=[
            {
                "reference_type": "url",
                "label": "Handoff self-link",
                "url": f"http://localhost:8767/handoffs/{uuid4()}",
            },
            {
                "reference_type": "schedule_run",
                "label": "Workflow run should not show as a duplicate user link",
                "reference_id": str(uuid4()),
                "url": "/workflows/00000000-0000-0000-0000-000000000000",
            },
            {
                "reference_type": "url",
                "label": "Candidate A",
                "url": "https://example.test/a",
            }
        ],
    )

    list_resp = await web_client.get("/handoffs")
    assert list_resp.status_code == 200
    assert "Handoffs" in list_resp.text
    assert "Which source should I use?" in list_resp.text
    assert "Reply needed" in list_resp.text
    # The page speaks one filter language now: a search box plus a state
    # dropdown, mirroring Activity.
    assert '<form method="GET" action="/handoffs"' in list_resp.text
    assert 'name="q"' in list_resp.text
    assert 'name="status"' in list_resp.text
    assert "Inbox" not in list_resp.text

    old_path_resp = await web_client.get("/inbox")
    assert old_path_resp.status_code == 404

    detail_resp = await web_client.get(f"/handoffs/{interaction['id']}")
    assert detail_resp.status_code == 200
    assert "Handoffs" in detail_resp.text
    assert "Pick A or B." in detail_resp.text
    assert "Candidate A" in detail_resp.text
    assert "Handoff self-link" not in detail_resp.text
    assert "Workflow run should not show" not in detail_resp.text
    # A Handoff is a Lucent-initiated conversation, so it renders the SAME
    # surface as /chat rather than a bespoke thread view: shared transcript
    # stylesheet, shared composer partial, shared conversation controller.
    assert "chat-surface.css" in detail_resp.text
    assert "id=\"messages\"" in detail_resp.text
    assert "id=\"chat-input\"" in detail_resp.text
    assert "id=\"agent-select\"" in detail_resp.text
    assert "id=\"model-select\"" in detail_resp.text
    assert "id=\"reasoning-select\"" in detail_resp.text
    assert "id=\"tool-approval-select\"" in detail_resp.text
    assert "LucentChatMessageUI.createConversation" in detail_resp.text
    assert "surface: 'embedded_chat'" in detail_resp.text
    # Context stays reachable, but behind a disclosure so it cannot squeeze the
    # transcript into a narrow column.
    assert "Context (1)" in detail_resp.text
    assert "lucent-orb" not in detail_resp.text
    assert "✦" not in detail_resp.text
    assert "Question from Lucent" in detail_resp.text
    assert "live session grounded" not in detail_resp.text
    assert "Lucent can see this Inbox message" not in detail_resp.text
    assert "Context Lucent brought" not in detail_resp.text
    assert "Inbox" not in detail_resp.text
    assert "Metadata" not in detail_resp.text
    assert "Dedupe key" not in detail_resp.text
    assert "Details" not in detail_resp.text
    async with db_pool.acquire() as conn:
        session_row = await conn.fetchrow(
                        """SELECT id, title, engine, model, agent_definition_id, metadata
               FROM llm_sessions
               WHERE organization_id = $1::uuid
                 AND user_id = $2::uuid
                 AND kind = 'embedded_chat'
                 AND metadata->>'interaction_id' = $3""",
            str(interaction_user["organization_id"]),
            str(interaction_user["id"]),
            str(interaction["id"]),
        )
        assert session_row is not None
        seeded_messages = await conn.fetch(
            "SELECT role, content, metadata FROM llm_messages WHERE session_id = $1 ORDER BY sequence",
            session_row["id"],
        )
    assert session_row["title"].startswith("Handoff:")
    assert session_row["model"]
    assert session_row["metadata"]["surface"] == "handoff"
    assert session_row["metadata"]["initiator"] == "lucent"
    assert session_row["metadata"]["participant_user_id"] == str(interaction_user["id"])
    assert session_row["metadata"]["interaction_id"] == str(interaction["id"])
    assert [(m["role"], m["content"]) for m in seeded_messages] == [
        ("assistant", "I found two memory candidates and need your call."),
    ]

    reply_resp = await web_client.post(
        f"/handoffs/{interaction['id']}/reply",
        data=_csrf_data(
            web_client,
            {
                "body": "Use source A.",
                "chat_session_id": str(session_row["id"]),
                "inline_chat": "1",
            },
        ),
        follow_redirects=False,
    )
    assert reply_resp.status_code == 303

    updated = await repo.get_interaction(
        interaction["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert updated["status"] == "responded"
    assert updated["messages"][-1]["body"] == "Use source A."
    assert updated["messages"][-1]["metadata"]["source"] == "inline-chat"
    assert updated["messages"][-1]["metadata"]["llm_session_id"] == str(session_row["id"])

    unread = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Workflow output ready",
        body="This is an informational handoff.",
        interaction_type="workflow_output",
        requires_response=False,
    )
    unread_detail = await web_client.get(f"/handoffs/{unread['id']}")
    assert unread_detail.status_code == 200
    assert "Workflow output ready" in unread_detail.text
    assert "Lucent messages needing attention" not in unread_detail.text


@pytest.mark.asyncio
async def test_resolved_handoff_renders_read_only_composer(web_client, db_pool, interaction_user):
    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Already handled",
        body="Lucent finished this.",
        interaction_type="handoff",
    )
    await repo.resolve_interaction(
        interaction_id=interaction["id"],
        org_id=str(interaction_user["organization_id"]),
        user_id=str(interaction_user["id"]),
    )

    resp = await web_client.get(f"/handoffs/{interaction['id']}")
    assert resp.status_code == 200
    # The composer still renders (the transcript keeps its shape) but is inert,
    # with the reason stated instead of a send button that silently fails.
    assert "id=\"chat-input\"" in resp.text
    assert "This handoff is closed" in resp.text
    assert "Start a new chat if you need more follow-up." in resp.text
    assert "Mark done" not in resp.text


@pytest.mark.asyncio
async def test_assistant_mirror_does_not_reopen_a_responded_handoff(
    db_pool,
    interaction_user,
):
    """Lucent replying inside the thread must not re-arm the question.

    ``daemon`` messages normally mean "new prompt, waiting for you". A reply in
    an ongoing conversation is the opposite, so it is mirrored with
    ``preserve_status`` and the Handoff stays ``responded``.
    """
    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Status shape",
        body="Pick one.",
        interaction_type="clarification",
        requires_response=True,
        status="waiting_on_user",
    )
    await repo.add_message(
        interaction_id=interaction["id"],
        org_id=str(interaction_user["organization_id"]),
        sender_type="user",
        sender_user_id=str(interaction_user["id"]),
        body="Option A",
    )
    responded = await repo.get_interaction(
        interaction["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert responded["status"] == "responded"

    await repo.add_message(
        interaction_id=interaction["id"],
        org_id=str(interaction_user["organization_id"]),
        sender_type="daemon",
        body="Done — I took option A.",
        preserve_status=True,
    )
    after = await repo.get_interaction(
        interaction["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert after["status"] == "responded"
    assert after["messages"][-1]["body"] == "Done — I took option A."


@pytest.mark.asyncio
async def test_handoff_detail_sets_csrf_cookie_without_existing_cookie(
    db_pool,
    interaction_user,
):
    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Session handoff",
        body="Start from Lucent.",
        interaction_type="handoff",
    )
    session_token = await create_session(db_pool, interaction_user["id"])
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: session_token},
    ) as client:
        resp = await client.get(f"/handoffs/{interaction['id']}")

    assert resp.status_code == 200
    csrf_cookie = resp.cookies.get(CSRF_COOKIE_NAME)
    assert csrf_cookie
    assert f'value="{csrf_cookie}"' in resp.text


@pytest.mark.asyncio
async def test_handoff_inline_chat_uses_session_and_mirrors_user_turn(
    web_client,
    db_pool,
    interaction_user,
    monkeypatch,
):
    seen: dict = {}
    fake_engine = _FakeHandoffChatEngine(seen)

    async def allow_model_access(*_args):
        return True

    monkeypatch.setattr("lucent.llm.get_engine_for_model", lambda _model: fake_engine)
    monkeypatch.setattr("lucent.model_registry.validate_model", lambda _model: None)
    monkeypatch.setattr(
        "lucent.api.routers.chat._can_user_access_model",
        allow_model_access,
    )
    monkeypatch.setattr(
        "lucent.model_registry.validate_reasoning_effort",
        lambda _model, _effort: None,
    )

    agent = await DefinitionRepository(db_pool).create_agent(
        name="lucent",
        description="Default Lucent chat agent",
        content="You are Lucent.",
        org_id=str(interaction_user["organization_id"]),
        created_by=str(interaction_user["id"]),
        status="active",
    )
    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Weather handoff",
        body="Wear something breathable.",
        interaction_type="handoff",
    )

    detail_resp = await web_client.get(f"/handoffs/{interaction['id']}")
    assert detail_resp.status_code == 200

    async with db_pool.acquire() as conn:
        session = await conn.fetchrow(
            """SELECT id::text, model, engine, agent_definition_id::text, metadata
               FROM llm_sessions
               WHERE metadata->>'interaction_id' = $1""",
            str(interaction["id"]),
        )
    assert session is not None
    assert session["engine"] == "langchain"
    assert session["model"]
    assert session["agent_definition_id"] == str(agent["id"])
    assert session["metadata"]["initiator"] == "lucent"

    stream_resp = await web_client.post(
        "/api/chat/stream-v2",
        json={
            "messages": [
                {"role": "assistant", "content": "Wear something breathable."},
                {"role": "user", "content": "Summarize that in one sentence."},
            ],
            "session_id": session["id"],
            "surface": "embedded_chat",
        },
    )
    assert stream_resp.status_code == 200
    assert "thin evening layer" in stream_resp.text
    assert seen["model"] == session["model"]

    updated = await repo.get_interaction(
        interaction["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert updated["status"] == "responded"
    # The thread is two-sided: the person's turn and Lucent's reply both land on
    # the Handoff, so the record never shows Lucent answering nothing.
    user_turns = [m for m in updated["messages"] if m["sender_type"] == "user"]
    assistant_turns = [m for m in updated["messages"] if m["sender_type"] == "daemon"]
    assert user_turns[-1]["body"] == "Summarize that in one sentence."
    assert user_turns[-1]["metadata"]["source"] == "llm_session"
    assert user_turns[-1]["metadata"]["llm_session_id"] == session["id"]
    assert assistant_turns[-1]["body"] == (
        "A breathable light outfit with a thin evening layer is enough."
    )
    assert assistant_turns[-1]["metadata"]["source"] == "llm_session"
    assert assistant_turns[-1]["metadata"]["llm_session_id"] == session["id"]


@pytest.mark.asyncio
async def test_handoff_reply_survives_reload_from_the_llm_session(
    web_client,
    db_pool,
    interaction_user,
    monkeypatch,
):
    """A reload must show what the person just watched arrive.

    The Handoff page renders the embedded LLM session, not the interaction
    message bodies, so the transcript — including Lucent's reply — has to be in
    that session. This guards the case where a turn streams its answer and the
    engine still returns nothing (tool-round limit, timeout, aborted stream).
    """
    seen: dict = {}
    fake_engine = _FakeHandoffChatEngine(seen)

    async def allow_model_access(*_args):
        return True

    monkeypatch.setattr("lucent.llm.get_engine_for_model", lambda _model: fake_engine)
    monkeypatch.setattr("lucent.model_registry.validate_model", lambda _model: None)
    monkeypatch.setattr(
        "lucent.api.routers.chat._can_user_access_model",
        allow_model_access,
    )
    monkeypatch.setattr(
        "lucent.model_registry.validate_reasoning_effort",
        lambda _model, _effort: None,
    )

    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Reload check",
        body="Original Lucent message.",
        interaction_type="handoff",
    )
    await web_client.get(f"/handoffs/{interaction['id']}")

    async with db_pool.acquire() as conn:
        session_id = await conn.fetchval(
            """SELECT id::text FROM llm_sessions
               WHERE metadata->>'interaction_id' = $1""",
            str(interaction["id"]),
        )

    stream_resp = await web_client.post(
        "/api/chat/stream-v2",
        json={
            "messages": [
                {"role": "assistant", "content": "Original Lucent message."},
                {"role": "user", "content": "What should I wear?"},
            ],
            "session_id": session_id,
            "surface": "embedded_chat",
        },
    )
    assert stream_resp.status_code == 200

    detail = await web_client.get(f"/api/chat/sessions/{session_id}")
    assert detail.status_code == 200
    transcript = [
        (m["role"], m["content"])
        for m in detail.json()["messages"]
        if m["role"] in {"user", "assistant"}
    ]
    assert ("user", "What should I wear?") in transcript
    assert any(
        role == "assistant" and "thin evening layer" in content
        for role, content in transcript
    )


@pytest.mark.asyncio
async def test_streamed_answer_is_persisted_when_engine_returns_nothing(
    web_client,
    db_pool,
    interaction_user,
    monkeypatch,
):
    """A reply the person watched arrive must survive a reload.

    This is the exact failure that made answers disappear: the stream carried
    the assistant's text, the engine returned None, and nothing was written to
    the transcript, so reloading showed the question with no answer.
    """
    monkeypatch.setattr(
        "lucent.llm.get_engine_for_model", lambda _model: _StreamedButNoReturnEngine()
    )
    monkeypatch.setattr("lucent.model_registry.validate_model", lambda _model: None)
    monkeypatch.setattr(
        "lucent.api.routers.chat._can_user_access_model", _allow_model_access
    )
    monkeypatch.setattr(
        "lucent.model_registry.validate_reasoning_effort",
        lambda _model, _effort: None,
    )

    repo = UserInteractionRepository(db_pool)
    interaction = await repo.create_interaction(
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
        created_by=interaction_user["id"],
        title="Evening plan",
        body="What should I wear tonight?",
        interaction_type="handoff",
    )
    await web_client.get(f"/handoffs/{interaction['id']}")

    async with db_pool.acquire() as conn:
        session_id = await conn.fetchval(
            """SELECT id::text FROM llm_sessions
               WHERE metadata->>'interaction_id' = $1""",
            str(interaction["id"]),
        )

    resp = await web_client.post(
        "/api/chat/stream-v2",
        json={
            "messages": [{"role": "user", "content": "What should I wear tonight?"}],
            "session_id": session_id,
            "surface": "embedded_chat",
        },
    )
    assert resp.status_code == 200

    detail = await web_client.get(f"/api/chat/sessions/{session_id}")
    replies = [
        m["content"]
        for m in detail.json()["messages"]
        if m["role"] == "assistant" and "light layer" in (m["content"] or "")
    ]
    assert replies == ["Wear a light layer for the evening."]


@pytest.mark.asyncio
async def test_workflow_user_interaction_action_triggers_handoff(
    api_client,
    db_pool,
    interaction_user,
):
    create_resp = await api_client.post(
        "/api/workflows",
        json={
            "title": "Handoff-only workflow",
            "description": "Sends a useful update without daemon task work.",
            "trigger_type": "manual",
            "actions": [
                {
                    "action_type": "user_interaction",
                    "title": "Review {workflow_title}",
                    "description": "Manual run completed and needs a decision.",
                    "interaction_type": "decision",
                    "requires_response": True,
                    "response_prompt": "Should Lucent create follow-up work?",
                    "references": [
                        {
                            "reference_type": "url",
                            "label": "Runbook",
                            "url": "https://example.test/runbook",
                        }
                    ],
                }
            ],
        },
    )
    assert create_resp.status_code == 200
    workflow = create_resp.json()

    trigger_resp = await api_client.post(f"/api/workflows/{workflow['id']}/trigger")
    assert trigger_resp.status_code == 200
    triggered = trigger_resp.json()
    assert triggered["request"] is None
    assert triggered["tasks"] == []
    assert len(triggered["interactions"]) == 1
    interaction_id = triggered["interactions"][0]["id"]

    repo = UserInteractionRepository(db_pool)
    detail = await repo.get_interaction(
        interaction_id,
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert detail["status"] == "waiting_on_user"
    assert detail["source"] == "workflow"
    assert detail["interaction_type"] == "decision"
    refs_by_type = {ref["reference_type"]: ref for ref in detail["references"]}
    assert set(refs_by_type) >= {"workflow", "schedule_run", "url"}
    assert refs_by_type["workflow"]["url"] == f"/workflows/{workflow['id']}"
    assert refs_by_type["schedule_run"]["url"] is None
    assert refs_by_type["schedule_run"]["metadata"]["workflow_id"] == workflow["id"]
    assert refs_by_type["schedule_run"]["metadata"]["request_id"] is None


# ============================================================================
# Handoff list UI — search, state filter, and the shared accent convention
# ============================================================================


async def _make_handoff(repo, user, *, title, body="Body text.", requires_response=False):
    return await repo.create_interaction(
        org_id=user["organization_id"],
        user_id=user["id"],
        created_by=user["id"],
        title=title,
        body=body,
        source="daemon",
        interaction_type="handoff",
        requires_response=requires_response,
    )


@pytest.mark.asyncio
async def test_handoff_search_matches_title(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    match = await _make_handoff(repo, interaction_user, title=f"Watershed {marker} plan")
    other = await _make_handoff(repo, interaction_user, title=f"Payroll {marker} question")

    resp = await web_client.get("/handoffs", params={"q": f"Watershed {marker}"})

    assert resp.status_code == 200
    assert match["title"] in resp.text
    assert other["title"] not in resp.text


@pytest.mark.asyncio
async def test_handoff_search_matches_body(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    match = await _make_handoff(
        repo,
        interaction_user,
        title=f"Unrelated {marker}",
        body=f"The gauging station near {marker} needs a decision.",
    )

    resp = await web_client.get("/handoffs", params={"q": marker})

    assert resp.status_code == 200
    assert match["title"] in resp.text


@pytest.mark.asyncio
async def test_handoff_search_wildcards_are_escaped(
    interaction_user, db_pool, web_client
):
    """A literal '%' must not match every handoff."""
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    await _make_handoff(repo, interaction_user, title=f"Escape probe {marker}")

    resp = await web_client.get("/handoffs", params={"q": "%"})

    assert resp.status_code == 200
    assert f"Escape probe {marker}" not in resp.text


@pytest.mark.asyncio
async def test_handoff_search_query_is_echoed_back(
    interaction_user, db_pool, web_client
):
    repo = UserInteractionRepository(db_pool)
    await _make_handoff(repo, interaction_user, title="Echo me")

    resp = await web_client.get("/handoffs", params={"q": "Echo me"})

    assert 'value="Echo me"' in resp.text


@pytest.mark.asyncio
async def test_reply_needed_uses_pink_border_and_a_neutral_surface(
    interaction_user, db_pool, web_client
):
    """Reply-needed moved from amber to the theme pink, border only.

    The card surface must stay neutral — tinting it was what degraded text
    contrast, so assert on the border class and the absence of any tint.
    """
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    await _make_handoff(
        repo,
        interaction_user,
        title=f"Needs a decision {marker}",
        requires_response=True,
    )

    resp = await web_client.get("/handoffs")

    assert "border-pink-500" in resp.text
    assert "border-amber-400" not in resp.text
    assert "bg-amber-50/70" not in resp.text
    assert "bg-primary-50/50" not in resp.text


@pytest.mark.asyncio
async def test_state_dropdown_replaces_the_pill_row(interaction_user, db_pool, web_client):
    resp = await web_client.get("/handoffs")

    assert '<select name="status" id="handoff-state"' in resp.text
    for value in ("active", "waiting_on_user", "responded", "resolved", "all"):
        assert f'value="{value}"' in resp.text


@pytest.mark.asyncio
async def test_state_filter_narrows_results(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    waiting = await _make_handoff(
        repo,
        interaction_user,
        title=f"Waiting item {marker}",
        requires_response=True,
    )

    resp = await web_client.get("/handoffs", params={"status": "waiting_on_user"})

    assert resp.status_code == 200
    assert waiting["title"] in resp.text


async def _bulk_close(web_client, ids, status, *, csrf=True):
    headers = {"X-CSRF-Token": web_client._csrf_token} if csrf else {}
    return await web_client.post(
        "/handoffs/bulk-close",
        json={"interaction_ids": [str(i) for i in ids], "status": status},
        headers=headers,
    )


@pytest.mark.asyncio
async def test_bulk_close_dismisses_many(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    items = [
        await _make_handoff(repo, interaction_user, title=f"Bulk dismiss {marker} {i}")
        for i in range(3)
    ]
    ids = [str(item["id"]) for item in items]

    resp = await _bulk_close(web_client, ids, "dismissed")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "dismissed"
    assert payload["summary"] == {"updated": 3, "unchanged": 0, "not_found": 0}
    assert [r["outcome"] for r in payload["results"]] == ["updated"] * 3
    assert [r["id"] for r in payload["results"]] == ids
    for item in items:
        detail = await repo.get_interaction(
            item["id"],
            interaction_user["organization_id"],
            user_id=interaction_user["id"],
        )
        assert detail["status"] == "dismissed"
        assert detail["dismissed_at"] is not None


@pytest.mark.asyncio
async def test_bulk_close_completes_many(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    items = [
        await _make_handoff(repo, interaction_user, title=f"Bulk complete {marker} {i}")
        for i in range(4)
    ]
    ids = [str(item["id"]) for item in items]

    resp = await _bulk_close(web_client, ids, "resolved")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"] == {"updated": 4, "unchanged": 0, "not_found": 0}
    for item in items:
        detail = await repo.get_interaction(
            item["id"],
            interaction_user["organization_id"],
            user_id=interaction_user["id"],
        )
        assert detail["status"] == "resolved"
        assert detail["resolved_at"] is not None


@pytest.mark.asyncio
async def test_bulk_close_is_idempotent(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    items = [
        await _make_handoff(repo, interaction_user, title=f"Idempotent {marker} {i}")
        for i in range(2)
    ]
    ids = [str(item["id"]) for item in items]

    first = await _bulk_close(web_client, ids, "dismissed")
    assert first.status_code == 200
    assert first.json()["summary"]["updated"] == 2
    before = []
    for item in items:
        detail = await repo.get_interaction(
            item["id"],
            interaction_user["organization_id"],
            user_id=interaction_user["id"],
        )
        before.append(detail["dismissed_at"])

    second = await _bulk_close(web_client, ids, "dismissed")

    assert second.status_code == 200
    payload = second.json()
    assert payload["summary"] == {"updated": 0, "unchanged": 2, "not_found": 0}
    assert [r["outcome"] for r in payload["results"]] == ["unchanged", "unchanged"]
    for item, timestamp in zip(items, before):
        detail = await repo.get_interaction(
            item["id"],
            interaction_user["organization_id"],
            user_id=interaction_user["id"],
        )
        assert detail["dismissed_at"] == timestamp


@pytest.mark.asyncio
async def test_bulk_close_rejects_unknown_status(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    item = await _make_handoff(repo, interaction_user, title="Unknown status probe")

    unknown = await _bulk_close(web_client, [str(item["id"])], "closed")

    assert unknown.status_code == 422
    assert "Invalid status" in unknown.json()["detail"]

    # A real schema status that is not a close target is refused too.
    not_close = await _bulk_close(web_client, [str(item["id"])], "open")
    assert not_close.status_code == 422
    assert "not a close status" in not_close.json()["detail"]

    detail = await repo.get_interaction(
        item["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert detail["status"] == "open"


@pytest.mark.asyncio
async def test_bulk_close_reports_mixed_outcomes(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    already = await _make_handoff(repo, interaction_user, title=f"Mixed done {marker}")
    pending = await _make_handoff(repo, interaction_user, title=f"Mixed open {marker}")
    await repo.dismiss_interaction(
        interaction_id=already["id"],
        org_id=interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    missing = str(uuid4())

    resp = await _bulk_close(web_client, [already["id"], pending["id"], missing], "dismissed")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"] == {"updated": 1, "unchanged": 1, "not_found": 1}
    outcomes = {r["id"]: r["outcome"] for r in payload["results"]}
    assert outcomes == {
        str(already["id"]): "unchanged",
        str(pending["id"]): "updated",
        missing: "not_found",
    }


@pytest.mark.asyncio
async def test_bulk_close_cross_user_id_does_not_leak(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    other = await UserRepository(db_pool).create(
        external_id=f"{interaction_user['external_id']}-other",
        provider="local",
        organization_id=interaction_user["organization_id"],
        email=f"{interaction_user['external_id']}-other@test.com",
        display_name="Other User",
    )
    foreign = await _make_handoff(repo, other, title="Belongs to another user")
    foreign_id = str(foreign["id"])
    nonexistent_id = str(uuid4())

    resp = await _bulk_close(web_client, [foreign_id, nonexistent_id], "dismissed")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"] == {"updated": 0, "unchanged": 0, "not_found": 2}
    # A foreign id and a nonexistent id are indistinguishable: identical keys,
    # same outcome, and no status/title/existence detail either way.
    for result in payload["results"]:
        assert set(result.keys()) == {"id", "outcome"}
        assert result["outcome"] == "not_found"
    assert {r["id"] for r in payload["results"]} == {foreign_id, nonexistent_id}

    unchanged = await repo.get_interaction(
        foreign_id,
        interaction_user["organization_id"],
        user_id=other["id"],
    )
    assert unchanged["status"] == "open"
    assert unchanged["dismissed_at"] is None


@pytest.mark.asyncio
async def test_bulk_close_batch_of_one_matches_single_item_path(
    interaction_user, db_pool, web_client
):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    via_bulk = await _make_handoff(repo, interaction_user, title=f"Batch one {marker}")
    via_single = await _make_handoff(repo, interaction_user, title=f"Single one {marker}")

    bulk_resp = await _bulk_close(web_client, [str(via_bulk["id"])], "resolved")
    single_resp = await web_client.post(
        f"/handoffs/{via_single['id']}/resolve",
        data=_csrf_data(web_client),
    )

    assert bulk_resp.status_code == 200
    assert single_resp.status_code == 303

    bulk_detail = await repo.get_interaction(
        via_bulk["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    single_detail = await repo.get_interaction(
        via_single["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert bulk_detail["status"] == single_detail["status"] == "resolved"
    assert bulk_detail["resolved_at"] is not None
    assert single_detail["resolved_at"] is not None
    assert bulk_detail["dismissed_at"] is None
    assert single_detail["dismissed_at"] is None
    assert bulk_detail["message_count"] == single_detail["message_count"] == 1


@pytest.mark.asyncio
async def test_bulk_close_rejects_oversized_and_empty_batches(
    interaction_user, db_pool, web_client
):
    oversized = await _bulk_close(web_client, [str(uuid4()) for _ in range(101)], "dismissed")
    empty = await _bulk_close(web_client, [], "dismissed")

    assert oversized.status_code == 400
    assert "At most 100" in oversized.json()["detail"]
    assert empty.status_code == 400
    assert "At least one" in empty.json()["detail"]


@pytest.mark.asyncio
async def test_bulk_close_requires_csrf(interaction_user, db_pool, web_client):
    repo = UserInteractionRepository(db_pool)
    item = await _make_handoff(repo, interaction_user, title="CSRF probe")

    resp = await _bulk_close(web_client, [str(item["id"])], "dismissed", csrf=False)

    assert resp.status_code == 403
    detail = await repo.get_interaction(
        item["id"],
        interaction_user["organization_id"],
        user_id=interaction_user["id"],
    )
    assert detail["status"] == "open"

# --- Selection UI: server-rendered markers -------------------------------
# The select-all / indeterminate behaviour is JavaScript; this repo has no JS
# test harness, so these tests pin the markup contract the script relies on.

ROW_CHECKBOX = '<input type="checkbox" data-handoff-select data-handoff-id='
SELECT_ALL_CHECKBOX = '<input type="checkbox" data-handoff-select-all'
BULK_BAR_HIDDEN = 'sticky bottom-0 z-20 mt-4 hidden'


@pytest.mark.asyncio
async def test_handoffs_list_renders_selection_controls_and_bulk_bar(
    interaction_user, db_pool, web_client
):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    first = await _make_handoff(repo, interaction_user, title=f"Open one {marker}")
    second = await _make_handoff(
        repo,
        interaction_user,
        title=f"Open two {marker}",
        requires_response=True,
    )

    resp = await web_client.get("/handoffs")

    assert resp.status_code == 200
    # One checkbox per open row, carrying the id the script sends back.
    assert resp.text.count(ROW_CHECKBOX) == 2
    assert f'data-handoff-id="{first["id"]}"' in resp.text
    assert f'data-handoff-id="{second["id"]}"' in resp.text
    # Header checkbox and the page-level open count.
    assert SELECT_ALL_CHECKBOX in resp.text
    assert 'aria-label="Select all open handoffs on this page"' in resp.text
    # Empty selection: the bar is rendered but hidden until a row is selected.
    assert 'data-handoff-bulk-bar' in resp.text
    assert BULK_BAR_HIDDEN in resp.text
    assert 'data-handoff-selection-count' in resp.text
    assert '0 handoffs selected' in resp.text
    assert 'data-handoff-action="dismiss"' in resp.text
    assert 'data-handoff-action="resolve"' in resp.text
    assert 'Mark completed' in resp.text
    # CSRF travels in the meta tag the script reads and the header it sends.
    assert '<meta name="csrf-token" content="test-csrf-inbox-token">' in resp.text
    assert 'X-CSRF-Token' in resp.text


@pytest.mark.asyncio
async def test_handoffs_list_empty_view_has_no_selection_controls(
    interaction_user, db_pool, web_client
):
    resp = await web_client.get("/handoffs")

    assert resp.status_code == 200
    assert "No handoffs" in resp.text
    assert SELECT_ALL_CHECKBOX not in resp.text
    assert ROW_CHECKBOX not in resp.text
    # The bar still ships (hidden) so the script has a stable target.
    assert 'data-handoff-bulk-bar' in resp.text
    assert BULK_BAR_HIDDEN in resp.text


@pytest.mark.asyncio
async def test_handoffs_list_resolved_view_has_no_selectable_rows(
    interaction_user, db_pool, web_client
):
    repo = UserInteractionRepository(db_pool)
    marker = uuid4().hex[:8]
    item = await _make_handoff(repo, interaction_user, title=f"Finished item {marker}")
    await _bulk_close(web_client, [item["id"]], "resolved")

    resp = await web_client.get("/handoffs", params={"status": "resolved"})

    assert resp.status_code == 200
    assert f"Finished item {marker}" in resp.text
    # Closed rows are not selectable, so neither control should render.
    assert SELECT_ALL_CHECKBOX not in resp.text
    assert ROW_CHECKBOX not in resp.text
    assert 'data-handoff-section' in resp.text
