"""Regression coverage for lookup-surface honesty (recon sites C and D).

C  get_request_details must echo the received id on the not-found path so an
   invented value is distinguishable from an out-of-scope one; the malformed
   branch already raises a self-describing ToolError.
D  get_skill_definition and get_hook_definition must distinguish nonexistent
   from ungranted: a nonexistent id is a not-found shape, an existing-but-
   ungranted one keeps the 403 refusal, and a malformed id is described as
   malformed. Existence of a definition the caller cannot read is never
   disclosed.

No database: context, repository and capability-gate seams are monkeypatched.
"""

import json
from uuid import uuid4

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from lucent.tools import definitions as definitions_mod
from lucent.tools import requests as requests_mod

_GATE_MESSAGE = (
    "This skill is not available in the current agent: it is not approved for "
    "this user. Approve it on the agent's page under Definitions, then retry."
)

_HOOK_GATE_MESSAGE = (
    "This hook is not available in the current agent: it is not approved for "
    "this user. Approve it on the agent's page under Definitions, then retry."
)


class _CaptureFastMCP:
    def __init__(self):
        self.registered = {}

    def tool(self, *args, **kwargs):
        def decorator(fn):
            self.registered[fn.__name__] = fn
            return fn

        return decorator


def _registered(module, register_name):
    fake = _CaptureFastMCP()
    getattr(module, register_name)(fake)
    return fake.registered


# ---------------------------------------------------------------- C: requests

@pytest.fixture
def get_request_details():
    return _registered(requests_mod, "register_request_tools")["get_request_details"]


def _patch_request_context(monkeypatch):
    async def _ctx():
        return (uuid4(), uuid4(), "owner", None, None)

    monkeypatch.setattr(requests_mod, "_get_current_user_context", _ctx)


async def test_get_request_details_malformed_id(monkeypatch, get_request_details):
    """A non-UUID is rejected as malformed and the value is echoed."""
    _patch_request_context(monkeypatch)

    with pytest.raises(ToolError) as exc:
        await get_request_details("not-a-uuid")

    assert "not-a-uuid" in str(exc.value)
    assert "UUID" in str(exc.value)


async def test_get_request_details_nonexistent_echoes_id(
    monkeypatch, get_request_details
):
    """The not-found body must echo the received id (this is the C fix)."""
    _patch_request_context(monkeypatch)

    class _Repo:
        async def get_request_with_tasks(self, *args, **kwargs):
            return None

    async def _repo():
        return _Repo()

    monkeypatch.setattr(requests_mod, "_get_request_repository", _repo)

    rid = str(uuid4())
    body = json.loads(await get_request_details(rid))

    assert "not found" in body["error"].lower()
    assert rid in body["error"]          # echoed in the message
    assert body["request_id"] == rid     # and available structurally


# ------------------------------------------------------------- D: definitions

@pytest.fixture
def get_skill_definition():
    return _registered(definitions_mod, "register_definition_tools")[
        "get_skill_definition"
    ]


def _patch_skill_context(monkeypatch):
    async def _ctx():
        return (uuid4(), uuid4(), "owner", None, None)

    monkeypatch.setattr(definitions_mod, "_get_current_user_context", _ctx)


async def test_get_skill_definition_malformed_id(monkeypatch, get_skill_definition):
    """A non-UUID is described as malformed, never as an approval state."""
    _patch_skill_context(monkeypatch)

    async def _lookup(*args, **kwargs):
        return None

    async def _gate(**kwargs):
        return None

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    body = json.loads(await get_skill_definition("not-a-uuid"))

    assert "not-a-uuid" in body["error"]
    assert "must be a UUID" in body["error"]
    assert "approved" not in body["error"].lower()


async def test_get_skill_definition_nonexistent_is_not_found(
    monkeypatch, get_skill_definition
):
    """Nonexistent id is not-found shaped; the gate must not run first.

    The gate is stubbed to return the real 403 message — the pre-fix code
    calls it first and returns 403, which this test rejects.
    """
    _patch_skill_context(monkeypatch)

    async def _lookup(*args, **kwargs):
        return None

    async def _gate(**kwargs):
        return _GATE_MESSAGE

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    sid = str(uuid4())
    body = json.loads(await get_skill_definition(sid))

    assert body.get("code") != 403
    assert "not found" in body["error"].lower()
    assert "approved for this user" not in body["error"]


async def test_get_skill_definition_ungranted_existing_refused(
    monkeypatch, get_skill_definition
):
    """An existing-but-ungranted skill keeps the 403 refusal."""
    _patch_skill_context(monkeypatch)
    sid = str(uuid4())

    async def _lookup(*args, **kwargs):
        return {"id": sid, "name": "readable-but-ungranted"}

    async def _gate(**kwargs):
        return _GATE_MESSAGE

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    body = json.loads(await get_skill_definition(sid))

    assert body["code"] == 403
    assert "not approved" in body["error"]


async def test_get_skill_definition_granted_returns_definition(
    monkeypatch, get_skill_definition
):
    """A granted skill returns the definition body unchanged."""
    _patch_skill_context(monkeypatch)
    sid = str(uuid4())
    skill = {"id": sid, "name": "granted-skill"}

    async def _lookup(*args, **kwargs):
        return skill

    async def _gate(**kwargs):
        return None

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    body = json.loads(await get_skill_definition(sid))

    assert body == skill


# ----------------------------------------------------- D': hook definitions

@pytest.fixture
def get_hook_definition():
    return _registered(definitions_mod, "register_definition_tools")[
        "get_hook_definition"
    ]


def _patch_hook_context(monkeypatch):
    async def _ctx():
        return (uuid4(), uuid4(), "owner", None, None)

    monkeypatch.setattr(definitions_mod, "_get_current_user_context", _ctx)


async def test_get_hook_definition_malformed_id(monkeypatch, get_hook_definition):
    """A non-UUID is described as malformed, never as an approval state."""
    _patch_hook_context(monkeypatch)

    async def _lookup(*args, **kwargs):
        return None

    async def _gate(**kwargs):
        return None

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    body = json.loads(await get_hook_definition("not-a-uuid"))

    assert "not-a-uuid" in body["error"]
    assert "must be a UUID" in body["error"]
    assert "approved" not in body["error"].lower()


async def test_get_hook_definition_nonexistent_is_not_found(
    monkeypatch, get_hook_definition
):
    """Nonexistent id is not-found shaped with the id echoed; gate runs after.

    The gate is stubbed to return the real 403 message — the pre-fix code
    calls it first and returns 403, which this test rejects.
    """
    _patch_hook_context(monkeypatch)

    async def _lookup(*args, **kwargs):
        return None

    async def _gate(**kwargs):
        return _HOOK_GATE_MESSAGE

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    hid = str(uuid4())
    body = json.loads(await get_hook_definition(hid))

    assert body == {"error": "Hook not found", "hook_id": hid}
    assert "approved for this user" not in body["error"]


async def test_get_hook_definition_ungranted_existing_refused(
    monkeypatch, get_hook_definition
):
    """An existing-but-ungranted hook keeps the 403 refusal body unchanged."""
    _patch_hook_context(monkeypatch)
    hid = str(uuid4())

    async def _lookup(*args, **kwargs):
        return {"id": hid, "name": "readable-but-ungranted"}

    async def _gate(**kwargs):
        return _HOOK_GATE_MESSAGE

    monkeypatch.setattr(definitions_mod, "_usage_get_definition_by_id", _lookup)
    monkeypatch.setattr(definitions_mod, "_capability_gate_error", _gate)

    body = json.loads(await get_hook_definition(hid))

    assert body == {"error": _HOOK_GATE_MESSAGE, "code": 403}
