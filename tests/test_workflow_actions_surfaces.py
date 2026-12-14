"""End-to-end shape contract at the REST authoring surfaces.

The pure normalizer is pinned in ``test_workflow_actions.py``. These tests
drive the real ``POST /api/schedules`` and ``POST /api/workflows`` handlers:
whatever a caller sends, the row that Postgres stores carries only the fields
the action's kind owns. They also prove a 16 KiB script survives a full
create → read → update → read round trip byte for byte.
"""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
import pytest_asyncio

from lucent.workflow_actions import normalize_workflow_action


def _inline(script: str = "print('{}')") -> dict:
    return {"source": "inline", "script": script}


async def _insert_template(db_pool, org_id: str) -> str:
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO sandbox_templates
               (organization_id, name, image, scope, status, created_by)
               VALUES ($1::uuid, 'adv-roundtrip-tpl', 'python:3.12-slim',
                       'built-in', 'approved', NULL)
               ON CONFLICT (organization_id, name)
               DO UPDATE SET image = EXCLUDED.image
               RETURNING id""",
            org_id,
        )
    return str(row["id"])


def _make_api_client(user):
    from lucent.api.app import create_app
    from lucent.api.deps import CurrentUser, get_current_user

    app = create_app()
    fake_user = CurrentUser(
        id=user["id"],
        organization_id=user["organization_id"],
        role=user.get("role", "member"),
        email=user.get("email"),
        display_name=user.get("display_name"),
        auth_method="api_key",
        api_key_scopes=["daemon-tasks"],
    )

    async def _override():
        return fake_user

    app.dependency_overrides[get_current_user] = _override
    return app, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


@pytest_asyncio.fixture
async def api_client(db_pool, capable_organization, test_user):
    app, client = _make_api_client(test_user)
    async with client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def cleanup(db_pool, capable_organization):
    yield
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM schedules WHERE organization_id = $1::uuid",
            str(capable_organization["id"]),
        )


async def _row_actions(db_pool, schedule_id: str) -> list[dict]:
    async with db_pool.acquire() as conn:
        raw = await conn.fetchval(
            "SELECT actions FROM schedules WHERE id = $1::uuid", schedule_id
        )
    if isinstance(raw, str):
        raw = json.loads(raw)
    return raw or []


# ── (a) script action POSTed with agent_type ────────────────────────────────


@pytest.mark.asyncio
async def test_a_script_posted_with_agent_type_stores_none_schedules(
    api_client, db_pool, capable_organization, cleanup
):
    org_id = str(capable_organization["id"])
    tpl = await _insert_template(db_pool, org_id)
    resp = await api_client.post(
        "/api/schedules",
        json={
            "title": "Adv A schedules",
            "schedule_type": "interval",
            "interval_seconds": 3600,
            "actions": [
                {
                    "action_type": "task",
                    "title": "Script with stray agent_type",
                    "task_kind": "script",
                    "agent_type": "code",
                    "execution_config": _inline(),
                    "sandbox_template_id": tpl,
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    actions = await _row_actions(db_pool, resp.json()["id"])
    assert "agent_type" not in actions[0], actions
    assert actions[0]["task_kind"] == "script"


@pytest.mark.asyncio
async def test_a_script_posted_with_agent_type_stores_none_workflows(
    api_client, db_pool, capable_organization, cleanup
):
    org_id = str(capable_organization["id"])
    tpl = await _insert_template(db_pool, org_id)
    resp = await api_client.post(
        "/api/workflows",
        json={
            "title": "Adv A workflows",
            "trigger_type": "manual",
            "actions": [
                {
                    "action_type": "task",
                    "title": "Script with stray agent_type",
                    "task_kind": "script",
                    "agent_type": "code",
                    "execution_config": _inline(),
                    "sandbox_template_id": tpl,
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    actions = await _row_actions(db_pool, resp.json()["id"])
    assert "agent_type" not in actions[0], actions
    assert actions[0]["task_kind"] == "script"


# ── (b) user_interaction carrying a task field ─────────────────────────────


@pytest.mark.asyncio
async def test_b_user_interaction_drops_task_fields_schedules(
    api_client, db_pool, capable_organization, cleanup
):
    resp = await api_client.post(
        "/api/schedules",
        json={
            "title": "Adv B schedules",
            "schedule_type": "interval",
            "interval_seconds": 3600,
            "actions": [
                {
                    "action_type": "user_interaction",
                    "title": "Ask a question",
                    "interaction_type": "clarification",
                    "requires_response": True,
                    "agent_type": "code",
                    "task_kind": "script",
                    "model": "gpt-test",
                    "execution_config": _inline(),
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    actions = await _row_actions(db_pool, resp.json()["id"])
    for foreign in (
        "agent_type",
        "task_kind",
        "model",
        "execution_config",
        "sandbox_template_id",
    ):
        assert foreign not in actions[0], (foreign, actions)


@pytest.mark.asyncio
async def test_b_user_interaction_drops_task_fields_workflows(
    api_client, db_pool, capable_organization, cleanup
):
    resp = await api_client.post(
        "/api/workflows",
        json={
            "title": "Adv B workflows",
            "trigger_type": "manual",
            "actions": [
                {
                    "action_type": "user_interaction",
                    "title": "Ask a question",
                    "interaction_type": "clarification",
                    "requires_response": True,
                    "agent_type": "code",
                    "task_kind": "script",
                    "model": "gpt-test",
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    actions = await _row_actions(db_pool, resp.json()["id"])
    for foreign in ("agent_type", "task_kind", "model"):
        assert foreign not in actions[0], (foreign, actions)


# ── (c) agent action needs no sandbox template ─────────────────────────────


@pytest.mark.asyncio
async def test_c_agent_action_without_sandbox_template_is_accepted(
    api_client, db_pool, capable_organization, cleanup
):
    resp = await api_client.post(
        "/api/schedules",
        json={
            "title": "Adv C",
            "schedule_type": "interval",
            "interval_seconds": 3600,
            "actions": [
                {
                    "action_type": "task",
                    "title": "Plain agent work",
                    "description": "No sandbox needed.",
                    "agent_type": "code",
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    actions = await _row_actions(db_pool, resp.json()["id"])
    assert "sandbox_template_id" not in actions[0]
    assert actions[0]["agent_type"] == "code"


# ── (d) script with no sandbox_template_id is REFUSED, naming the field ───


@pytest.mark.asyncio
async def test_d_script_without_sandbox_template_refused_naming_field(
    api_client, db_pool, capable_organization, cleanup
):
    resp = await api_client.post(
        "/api/schedules",
        json={
            "title": "Adv D",
            "schedule_type": "interval",
            "interval_seconds": 3600,
            "actions": [
                {
                    "action_type": "task",
                    "title": "Script without template",
                    "task_kind": "script",
                    "execution_config": _inline(),
                }
            ],
        },
    )
    assert resp.status_code == 422, resp.text
    assert "sandbox_template_id" in resp.json()["detail"]
    assert "Script without template" in resp.json()["detail"]


# ── (e) idempotence ────────────────────────────────────────────────────────


def test_e_normalizing_twice_is_identical():
    action = {
        "action_type": "task",
        "title": "Idempotent",
        "task_kind": "script",
        "agent_type": "code",
        "execution_config": _inline(),
        "sandbox_template_id": "tpl",
        "description": None,
    }
    once = normalize_workflow_action(action, index=0, strict=True)
    twice = normalize_workflow_action(once, index=0, strict=True)
    assert twice == once


# ── 16KB script survives create -> read -> update -> read byte for byte ───


def _big_script(seed: str) -> str:
    body = ("#!/usr/bin/env python3\n# %s\n" % seed) + ("print('x')\n" * 1600)
    assert len(body.encode()) >= 16 * 1024
    return body


@pytest.mark.asyncio
async def test_f_16kb_script_round_trips_through_create_read_update_read(
    api_client, db_pool, capable_organization, cleanup
):
    org_id = str(capable_organization["id"])
    tpl = await _insert_template(db_pool, org_id)
    first = _big_script("first")
    second = _big_script("second")
    assert first != second
    assert len(first.encode()) >= 16384 and len(second.encode()) >= 16384

    created = await api_client.post(
        "/api/schedules",
        json={
            "title": "Adv F",
            "schedule_type": "interval",
            "interval_seconds": 3600,
            "actions": [
                {
                    "action_type": "task",
                    "title": "Big script",
                    "task_kind": "script",
                    "execution_config": _inline(first),
                    "sandbox_template_id": tpl,
                }
            ],
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    got1 = (await _row_actions(db_pool, sid))[0]["execution_config"]["script"]
    assert hashlib.sha256(got1.encode()).hexdigest() == hashlib.sha256(
        first.encode()
    ).hexdigest()

    updated = await api_client.put(
        f"/api/schedules/{sid}",
        json={
            "actions": [
                {
                    "action_type": "task",
                    "title": "Big script v2",
                    "task_kind": "script",
                    "execution_config": _inline(second),
                    "sandbox_template_id": tpl,
                }
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    got2 = (await _row_actions(db_pool, sid))[0]["execution_config"]["script"]
    assert hashlib.sha256(got2.encode()).hexdigest() == hashlib.sha256(
        second.encode()
    ).hexdigest()
    assert got2.encode() == second.encode()
