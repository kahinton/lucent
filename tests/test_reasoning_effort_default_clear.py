"""An explicit ``null`` reasoning_effort clears the conversation's preference.

The web composer's "Reasoning: default" option sends ``reasoning_effort: null``
explicitly. That must mean "forget the saved value", which is distinct from
omitting the field entirely ("keep using the saved value"). Both used to
collapse to the same fallback, so a stored ``low`` was re-resolved from the
session row on every turn and written straight back — the select snapped back.
"""

from __future__ import annotations

import types
import uuid

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.auth_providers import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, create_session
from lucent.db.llm_sessions import LLMSessionRepository

_MODEL = "gpt-5.1"


class _CapturingEngine:
    """Records the kwargs the turn was built with and answers instantly."""

    name = "langchain"

    def __init__(self, seen: dict):
        self.seen = seen

    async def run_session_streaming(self, **kwargs):
        from lucent.llm.engine import SessionEvent, SessionEventType

        self.seen.update(kwargs)
        kwargs["on_event"](
            SessionEvent(type=SessionEventType.MESSAGE, content="cleared")
        )
        return "cleared"


async def _allow_model_access(*_args, **_kwargs):
    return True


def _stub_turn_build(monkeypatch, seen: dict) -> _CapturingEngine:
    engine = _CapturingEngine(seen)

    async def fake_resolve_engine(*_args, **_kwargs):
        return types.SimpleNamespace(engine=engine, backend=None, source="test")

    monkeypatch.setattr("lucent.llm.get_engine_for_model", lambda _model: engine)
    monkeypatch.setattr(
        "lucent.llm.engine_resolution.resolve_engine", fake_resolve_engine
    )
    monkeypatch.setattr("lucent.model_registry.validate_model", lambda _model: None)
    monkeypatch.setattr(
        "lucent.model_registry.validate_reasoning_effort",
        lambda _model, _effort: None,
    )
    monkeypatch.setattr(
        "lucent.api.routers.chat._can_user_access_model", _allow_model_access
    )
    return engine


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
            CSRF_COOKIE_NAME: "test-csrf-reasoning-clear",
        },
    ) as client:
        yield client


async def _stored_effort(db_pool, session_id: str):
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT reasoning_effort FROM llm_sessions WHERE id = $1::uuid",
            session_id,
        )


@pytest_asyncio.fixture
async def low_session(db_pool, test_user):
    """A conversation that already holds ``low``, like the snapped-back one."""
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Reasoning default",
        engine="langchain",
        model=_MODEL,
        reasoning_effort="low",
    )
    assert await _stored_effort(db_pool, str(session["id"])) == "low"
    return session


@pytest.mark.asyncio
async def test_explicit_null_clears_the_stored_reasoning_effort(
    web_client, db_pool, low_session, monkeypatch
):
    seen: dict = {}
    _stub_turn_build(monkeypatch, seen)

    resp = await web_client.post(
        "/api/chat/stream-v2",
        json={
            "messages": [{"role": "user", "content": "hi"}],
            "session_id": str(low_session["id"]),
            "surface": "chat",
            # Explicitly present and null: the UI's "Reasoning: default".
            "reasoning_effort": None,
        },
    )
    assert resp.status_code == 200

    assert await _stored_effort(db_pool, str(low_session["id"])) is None
    # And the turn actually ran without an override, not with the old value.
    assert seen.get("reasoning_effort") is None


@pytest.mark.asyncio
async def test_absent_reasoning_effort_keeps_the_session_default(
    web_client, db_pool, low_session, monkeypatch
):
    seen: dict = {}
    _stub_turn_build(monkeypatch, seen)

    resp = await web_client.post(
        "/api/chat/stream-v2",
        json={
            "messages": [{"role": "user", "content": "hi"}],
            "session_id": str(low_session["id"]),
            "surface": "chat",
            # Field omitted entirely: existing clients keep today's behaviour.
        },
    )
    assert resp.status_code == 200

    assert await _stored_effort(db_pool, str(low_session["id"])) == "low"
    assert seen.get("reasoning_effort") == "low"
