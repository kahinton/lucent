"""Tests for the hook and definition command groups and deeper activity.

Covers:

* ``hook`` — list/get/create/update/delete/approve/reject against the
  ``/api/definitions/hooks`` REST surface, including the config/``--tool``
  shorthand and the destructive-delete confirmation contract;
* ``definition`` — the aggregated proposals queue and the per-kind
  approve/reject decisions;
* ``activity`` — the background section (scheduler, backlog, approvals,
  proposals, handoffs) and its graceful degradation when a secondary endpoint
  is unavailable;
* the ``cli`` allowlist boundary for definition decisions, in both directions:
  a cli key can approve a proposed skill and reject a proposed hook, while it
  is still 403 on operator surfaces and on every other definition mutation.

The HTTP layer for the command tests is a recording stub; no network. The
boundary tests run against the disposable test database (port 5434).
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.cli.commands import activity as activity_cmd
from lucent.cli.commands import definition as definition_cmd
from lucent.cli.commands import hook as hook_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import _PARSER_FACTORIES, COMMANDS
from lucent.db import ApiKeyRepository, DefinitionRepository, UserRepository

HOOK_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SKILL_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
REQUEST_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
STUB_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


# ---------------------------------------------------------------------------
# Command-test helpers
# ---------------------------------------------------------------------------


def _config(json_output: bool = False) -> CliConfig:
    return CliConfig(
        host="http://test",
        api_key="hs_test",
        output="json" if json_output else "human",
    )


def _parser(module: Any) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command")
    module.add_parser(subparsers)
    return parser


def _parse(module: Any, group: str, *argv: str) -> argparse.Namespace:
    return _parser(module).parse_args([group, *argv])


class StubApi:
    """A recording stand-in for :class:`ApiClient`, FIFO per HTTP method."""

    def __init__(self, responses: dict[str, list[Any]] | None = None) -> None:
        self.responses = {
            method: list(payloads) for method, payloads in (responses or {}).items()
        }
        self.calls: list[dict[str, Any]] = []

    def _call(self, method: str, path: str, payload: dict[str, Any]) -> Any:
        self.calls.append({"method": method, "path": path, **payload})
        queue = self.responses.get(method) or []
        if not queue:
            raise AssertionError(f"unexpected {method} {path}")
        return queue.pop(0)

    def get(self, path: str, *, params: Any = None) -> Any:
        return self._call("GET", path, {"params": params})

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self._call("POST", path, {"json": json})

    def patch(self, path: str, *, json: Any = None) -> Any:
        return self._call("PATCH", path, {"json": json})

    def delete(self, path: str) -> Any:
        return self._call("DELETE", path, {})

    def close(self) -> None:  # pragma: no cover - injected client is not closed
        pass


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _run(
    module: Any,
    group: str,
    argv: list[str],
    *,
    api: Any,
    config: CliConfig | None = None,
    stdin: io.StringIO | None = None,
    confirm: Any = None,
) -> tuple[int, str]:
    out = io.StringIO()
    accepted = inspect.signature(module.run).parameters
    kwargs: dict[str, Any] = {"client": api, "stdout": out}
    if "stdin" in accepted:
        kwargs["stdin"] = stdin if stdin is not None else io.StringIO("")
    if "confirm" in accepted:
        kwargs["confirm"] = confirm
    with contextlib.redirect_stdout(out):
        code = module.run(
            _parse(module, group, *argv),
            config if config is not None else _config(),
            **kwargs,
        )
    return code, out.getvalue()


def _run_activity(
    argv: list[str], *, api: Any, config: CliConfig | None = None
) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = activity_cmd.run(
            _parse(activity_cmd, "activity", *argv),
            config if config is not None else _config(),
            client=api,
            stdout=out,
        )
    return code, out.getvalue()


def _hook_row(**extra: Any) -> dict[str, Any]:
    row = {
        "id": HOOK_ID,
        "name": "audit-tool-calls",
        "description": "Record every tool call.",
        "trigger_event": "before_tool_call",
        "action_type": "command",
        "status": "proposed",
        "scope": "instance",
        "config": {"tool_names": ["read_file", "grep"], "timeout_seconds": 5},
        "content": "print('audit')\n",
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-01T10:00:00+00:00",
    }
    row.update(extra)
    return row


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_hook_and_definition_groups_are_auto_discovered() -> None:
    assert COMMANDS["hook"] is hook_cmd.run
    assert COMMANDS["definition"] is definition_cmd.run
    assert _PARSER_FACTORIES["hook"] is hook_cmd.add_parser
    assert _PARSER_FACTORIES["definition"] is definition_cmd.add_parser


# ---------------------------------------------------------------------------
# hook list / get
# ---------------------------------------------------------------------------


def test_hook_list_forwards_status_and_renders_trigger_tools() -> None:
    payload = {
        "items": [_hook_row()],
        "total_count": 1,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    api = StubApi({"GET": [payload]})
    code, out = _run(hook_cmd, "hook", ["list", "--status", "proposed"], api=api)

    assert code == 0
    assert api.calls[0]["path"] == "/api/definitions/hooks"
    assert api.calls[0]["params"] == {"limit": 25, "offset": 0, "status": "proposed"}
    assert "proposed" in out
    assert "trigger: before_tool_call · action: command" in out
    assert "tools:   read_file, grep" in out
    assert "\x1b[" not in out


def test_hook_list_json_envelope() -> None:
    payload = {"items": [_hook_row()], "total_count": 1, "offset": 0,
               "limit": 25, "has_more": False}
    api = StubApi({"GET": [payload]})
    code, out = _run(
        hook_cmd, "hook", ["list"], api=api, config=_config(True)
    )

    assert code == 0
    data = json.loads(out)["data"]
    assert data["action"] == "list"
    assert data["total_count"] == 1


def test_hook_get_prints_config_tools_and_script_body() -> None:
    api = StubApi({"GET": [_hook_row()]})
    code, out = _run(hook_cmd, "hook", ["get", HOOK_ID], api=api)

    assert code == 0
    assert api.calls[0]["path"] == f"/api/definitions/hooks/{HOOK_ID}"
    assert "trigger:     before_tool_call" in out
    assert "tools: read_file, grep" in out
    assert '"timeout_seconds": 5' in out
    assert "print('audit')" in out


# ---------------------------------------------------------------------------
# hook create / update / delete
# ---------------------------------------------------------------------------


def test_hook_create_sends_proposed_instance_body_and_tool_shorthand() -> None:
    created = _hook_row()
    api = StubApi({"POST": [created]})
    code, out = _run(
        hook_cmd,
        "hook",
        [
            "create",
            "--name",
            "audit-tool-calls",
            "--action-type",
            "command",
            "--content",
            "print('audit')\n",
            "--tool",
            "read_file",
            "--tool",
            "grep",
            "--proposal-reason",
            "audit every call",
        ],
        api=api,
    )

    assert code == 0
    assert api.calls[0]["path"] == "/api/definitions/hooks"
    body = api.calls[0]["json"]
    assert body["name"] == "audit-tool-calls"
    assert body["action_type"] == "command"
    assert body["trigger_event"] == "before_tool_call"
    assert body["status"] == "proposed"
    assert body["scope"] == "instance"
    assert body["content"] == "print('audit')\n"
    assert body["config"] == {"tool_names": ["read_file", "grep"]}
    assert body["proposal_reason"] == "audit every call"
    assert "hook approve" in out


def test_hook_create_reads_content_from_stdin() -> None:
    api = StubApi({"POST": [_hook_row()]})
    code, _ = _run(
        hook_cmd,
        "hook",
        [
            "create",
            "--name",
            "n",
            "--action-type",
            "command",
            "--content-file",
            "-",
        ],
        api=api,
        stdin=io.StringIO("body from stdin"),
    )

    assert code == 0
    assert api.calls[0]["json"]["content"] == "body from stdin"


def test_hook_update_merges_tools_into_existing_config() -> None:
    existing = _hook_row(config={"timeout_seconds": 5, "pass_input": True})
    updated = _hook_row(config={
        "timeout_seconds": 5, "pass_input": True, "tool_names": ["read_file"]
    })
    api = StubApi({"GET": [existing], "PATCH": [updated]})
    code, _ = _run(
        hook_cmd, "hook", ["update", HOOK_ID, "--tool", "read_file"], api=api
    )

    assert code == 0
    assert api.calls[0]["method"] == "GET"
    assert api.calls[1]["method"] == "PATCH"
    assert api.calls[1]["path"] == f"/api/definitions/hooks/{HOOK_ID}"
    assert api.calls[1]["json"]["config"] == {
        "timeout_seconds": 5,
        "pass_input": True,
        "tool_names": ["read_file"],
    }


def test_hook_update_refuses_when_nothing_changes() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(hook_cmd, "hook", ["update", HOOK_ID], api=api)
    assert excinfo.value.exit_code == 2
    assert not api.calls


def test_hook_delete_requires_confirmation_on_non_tty() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(hook_cmd, "hook", ["delete", HOOK_ID], api=api)
    assert excinfo.value.code == "confirmation_required"
    assert not api.calls


def test_hook_delete_with_yes_calls_delete() -> None:
    api = StubApi({"DELETE": [None]})
    code, out = _run(hook_cmd, "hook", ["delete", HOOK_ID, "--yes"], api=api)

    assert code == 0
    assert api.calls == [{"method": "DELETE",
                          "path": f"/api/definitions/hooks/{HOOK_ID}"}]
    assert f"Deleted hook {HOOK_ID}" in out


def test_hook_delete_honours_an_interactive_decline() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            hook_cmd,
            "hook",
            ["delete", HOOK_ID],
            api=api,
            stdin=FakeTTY("n\n"),
        )
    assert excinfo.value.code == "cancelled"
    assert not api.calls


# ---------------------------------------------------------------------------
# hook approve / reject
# ---------------------------------------------------------------------------


def test_hook_approve_posts_to_the_decision_route() -> None:
    api = StubApi({"POST": [_hook_row(status="active")]})
    code, out = _run(hook_cmd, "hook", ["approve", HOOK_ID], api=api)

    assert code == 0
    assert api.calls[0]["path"] == f"/api/definitions/hooks/{HOOK_ID}/approve"
    assert "Approved hook" in out


def test_hook_reject_sends_a_reason_and_requires_a_non_blank_one() -> None:
    api = StubApi({"POST": [_hook_row(status="rejected")]})
    code, out = _run(
        hook_cmd,
        "hook",
        ["reject", HOOK_ID, "--reason", "unsafe command"],
        api=api,
    )
    assert code == 0
    assert api.calls[0]["path"] == f"/api/definitions/hooks/{HOOK_ID}/reject"
    assert api.calls[0]["json"] == {"reason": "unsafe command"}
    assert "Rejected hook" in out

    with pytest.raises(CliError):
        _run(
            hook_cmd, "hook", ["reject", HOOK_ID, "--reason", "   "], api=StubApi({})
        )


# ---------------------------------------------------------------------------
# definition proposals / decisions
# ---------------------------------------------------------------------------


def _proposals_payload() -> dict[str, Any]:
    return {
        "agents": [{"id": HOOK_ID, "name": "planner", "status": "proposed",
                    "proposal_reason": "new planner"}],
        "skills": [{"id": SKILL_ID, "name": "deploy", "status": "proposed"}],
        "mcp_servers": [{"id": STUB_ID, "name": "github", "status": "proposed"}],
        "hooks": [{"id": HOOK_ID, "name": "audit", "status": "owner_approved"}],
        "managed_tools": [{"id": STUB_ID, "name": "lookup", "status": "proposed"}],
        "total": 5,
    }


def test_definition_proposals_aggregate_and_render_every_kind() -> None:
    api = StubApi({"GET": [_proposals_payload()]})
    code, out = _run(definition_cmd, "definition", ["proposals"], api=api)

    assert code == 0
    assert api.calls[0]["path"] == "/api/definitions/proposals"
    assert "Pending definition proposals: 5" in out
    for kind in ("agents", "skills", "hooks", "mcp-servers", "tools"):
        assert kind in out
    assert "agents|skills|hooks" in out
    assert "\x1b[" not in out


def test_definition_proposals_kind_filter_and_json() -> None:
    api = StubApi({"GET": [_proposals_payload()]})
    code, out = _run(
        definition_cmd,
        "definition",
        ["proposals", "--kind", "skills"],
        api=api,
        config=_config(True),
    )

    assert code == 0
    data = json.loads(out)["data"]
    assert data["filtered"] is True
    assert list(data["kinds"]) == ["skills"]
    assert data["total"] == 1


def test_definition_approve_uses_the_per_kind_route() -> None:
    api = StubApi({"POST": [{"id": SKILL_ID, "name": "deploy", "status": "active"}]})
    code, out = _run(
        definition_cmd, "definition", ["approve", "skills", SKILL_ID], api=api
    )

    assert code == 0
    assert api.calls[0]["path"] == f"/api/definitions/skills/{SKILL_ID}/approve"
    assert "Approved skill" in out


def test_definition_reject_sends_the_reason() -> None:
    api = StubApi({"POST": [{"id": HOOK_ID, "name": "audit", "status": "rejected"}]})
    code, out = _run(
        definition_cmd,
        "definition",
        ["reject", "hooks", HOOK_ID, "--reason", "unsafe"],
        api=api,
    )

    assert code == 0
    assert api.calls[0]["path"] == f"/api/definitions/hooks/{HOOK_ID}/reject"
    assert api.calls[0]["json"] == {"reason": "unsafe"}
    assert "Rejected hook" in out


# ---------------------------------------------------------------------------
# activity background
# ---------------------------------------------------------------------------


def test_activity_shows_background_state() -> None:
    summary = {
        "requests": {"total": 1, "active": 1, "pending": 0, "completed": 0},
        "tasks": {"total": 2, "running": 1, "queued": 1, "completed": 0},
    }
    active = {
        "items": [],
        "total_count": 0,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    scheduler = {"total": 12, "active": 8, "paused": 3, "completed": 1,
                 "due_now": 2}
    queue = {
        "items": [
            {"request_id": REQUEST_ID, "request_approval_status": "pending_approval"},
            {"request_id": REQUEST_ID, "request_approval_status": "pending_approval"},
            {"request_id": STUB_ID, "request_approval_status": "approved"},
        ],
        "total_count": 3,
        "offset": 0,
        "limit": 100,
        "has_more": False,
    }
    ready = {"items": [], "total_count": 5, "offset": 0, "limit": 1,
             "has_more": True}
    api = StubApi(
        {
            "GET": [
                summary,
                active,
                scheduler,
                queue,
                ready,
                _proposals_payload(),
                {"count": 4},
            ]
        }
    )
    code, out = _run_activity([], api=api)

    assert code == 0
    assert api.calls[2]["path"] == "/api/schedules/summary"
    assert api.calls[3]["path"] == "/api/requests/queue"
    assert api.calls[3]["params"] == {"limit": 100}
    assert api.calls[4]["path"] == "/api/requests/queue/pending"
    assert api.calls[5]["path"] == "/api/definitions/proposals"
    assert api.calls[6]["path"] == "/api/handoffs/attention-count"

    assert "Background" in out
    assert "scheduler: 12 workflow(s) · 8 active · 2 due now" in out
    assert "backlog:   3 queued task(s) · 5 ready to dispatch" in out
    assert "1 request(s) awaiting approval" in out
    assert "5 pending definition proposal(s)" in out
    assert "handoffs:  4 awaiting a human reply" in out
    assert "\x1b[" not in out


def test_activity_json_includes_normalised_background() -> None:
    summary = {"requests": {}, "tasks": {}}
    active = {"items": [], "total_count": 0, "offset": 0, "limit": 25,
              "has_more": False}
    queue = {
        "items": [
            {"request_id": REQUEST_ID, "request_approval_status": "pending_approval"}
        ],
        "total_count": 1,
    }
    api = StubApi(
        {
            "GET": [
                summary,
                active,
                {"total": 0, "active": 0, "paused": 0, "completed": 0,
                 "due_now": 0},
                queue,
                {"total_count": 0},
                _proposals_payload(),
                {"count": 2},
            ]
        }
    )
    code, out = _run_activity([], api=api, config=_config(True))

    assert code == 0
    background = json.loads(out)["data"]["background"]
    assert background["scheduler"]["due_now"] == 0
    assert background["backlog"]["pending_request_approvals"] == 1
    assert background["backlog"]["ready_tasks"] == 0
    assert background["proposals"]["total"] == 5
    assert background["handoffs"]["count"] == 2


def test_activity_degrades_when_background_routes_are_unavailable() -> None:
    summary = {"requests": {}, "tasks": {}}
    active = {"items": [], "total_count": 0, "offset": 0, "limit": 25,
              "has_more": False}
    # Only the two required endpoints answer; every background GET raises.
    api = StubApi({"GET": [summary, active]})
    code, out = _run_activity([], api=api, config=_config(True))

    assert code == 0
    data = json.loads(out)["data"]
    assert data["action"] == "activity"
    assert set(data) == {
        "action",
        "summary",
        "items",
        "total_count",
        "offset",
        "limit",
        "has_more",
    }


# ---------------------------------------------------------------------------
# cli-scope boundary for definition decisions (real ASGI app + test DB)
# ---------------------------------------------------------------------------


def _bearer(plain_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain_key}"}


async def _mint_key(pool, user, scopes, *, prefix="cli"):
    repo = ApiKeyRepository(pool)
    record, plain_key = await repo.create(
        user_id=user["id"],
        organization_id=user["organization_id"],
        name=f"{prefix}:{uuid4().hex[:8]}",
        scopes=scopes,
        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
    )
    return record, plain_key


@pytest_asyncio.fixture
async def raw_client():
    app = create_app()
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def owner_user(db_pool, test_organization, clean_test_data):
    user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}owner",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}owner@test.com",
        display_name=f"{clean_test_data}Owner",
        role="owner",
    )
    return user


@pytest_asyncio.fixture
async def owner_cli_key(db_pool, owner_user):
    return await _mint_key(db_pool, owner_user, ["cli"])


@pytest.mark.asyncio
async def test_cli_key_can_approve_a_proposed_skill(
    db_pool, raw_client, owner_user, owner_cli_key
):
    skill = await DefinitionRepository(db_pool).create_skill(
        name=f"skill-{uuid4().hex[:8]}",
        description="proposed by a teammate",
        content="do the thing",
        org_id=str(owner_user["organization_id"]),
        created_by=str(owner_user["id"]),
        status="proposed",
        scope="instance",
    )
    _record, plain_key = owner_cli_key

    response = await raw_client.post(
        f"/api/definitions/skills/{skill['id']}/approve",
        headers=_bearer(plain_key),
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "active"


@pytest.mark.asyncio
async def test_cli_key_can_reject_a_proposed_hook(
    db_pool, raw_client, owner_user, owner_cli_key
):
    hook = await DefinitionRepository(db_pool).create_hook(
        name=f"hook-{uuid4().hex[:8]}",
        description="command hook",
        trigger_event="before_tool_call",
        action_type="command",
        config={"tool_names": ["*"]},
        org_id=str(owner_user["organization_id"]),
        created_by=str(owner_user["id"]),
        content="print('x')",
        status="proposed",
        scope="instance",
    )
    _record, plain_key = owner_cli_key

    response = await raw_client.post(
        f"/api/definitions/hooks/{hook['id']}/reject",
        headers=_bearer(plain_key),
        json={"reason": "runs an unvetted command"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "rejected"


@pytest.mark.parametrize(
    "path",
    ["/api/secrets", "/api/users", "/api/organizations"],
)
@pytest.mark.asyncio
async def test_cli_key_still_rejected_on_operator_surfaces(
    raw_client, owner_cli_key, path
):
    _record, plain_key = owner_cli_key
    response = await raw_client.get(path, headers=_bearer(plain_key))
    assert response.status_code == 403, response.text
    assert "cli" in response.text


@pytest.mark.asyncio
async def test_cli_key_still_rejected_on_other_definition_mutations(
    raw_client, owner_cli_key
):
    """Only agents/skills/hooks approve|reject were admitted; prove the rest."""
    _record, plain_key = owner_cli_key
    headers = _bearer(plain_key)
    unknown = uuid4()

    attempts = [
        ("post", "/api/definitions/skills", {"json": {"name": "x"}}),
        (
            "post",
            f"/api/definitions/mcp-servers/{unknown}/approve",
            {},
        ),
        (
            "post",
            f"/api/definitions/tools/{unknown}/approve",
            {},
        ),
        (
            "post",
            f"/api/definitions/proposals/skill/{unknown}/reject",
            {"json": {"reason": "no"}},
        ),
        ("patch", f"/api/definitions/hooks/{unknown}", {"json": {"name": "x"}}),
        ("delete", f"/api/definitions/hooks/{unknown}", {}),
    ]
    for method, path, kwargs in attempts:
        response = await getattr(raw_client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method} {path}: {response.text}"
        assert "cli" in response.text
