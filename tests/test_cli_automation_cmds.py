"""Tests for the automation CLI surface.

Covers ``agent``, ``skill``, ``workflow``, and ``schedule``:

* each module follows the auto-discovery convention (``add_parser`` + ``run``)
  and is wired into ``lucent.cli.main.COMMANDS``;
* cron expressions are accepted and rejected against the server's grammar;
* a weak webhook secret is refused before any request is sent;
* a workflow hard delete names what will be destroyed and never defaults to
  yes (non-TTY refusal, an explicit decline, and ``--yes``);
* an ordered action list is accepted from a file and from stdin;
* the ``--json`` envelope for list and get;
* a webhook secret (and its stored hash) is never echoed by any read path;
* zero ANSI escapes in non-TTY output.

The HTTP layer is mocked with a recording stub; no network and no database.
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

import pytest

from lucent.cli.commands import agent as agent_cmd
from lucent.cli.commands import schedule as schedule_cmd
from lucent.cli.commands import skill as skill_cmd
from lucent.cli.commands import workflow as workflow_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import _PARSER_FACTORIES, COMMANDS

AGENT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SKILL_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
WORKFLOW_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
SCHEDULE_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"

ACTIONS_PATH = "/api/workflows"


# ---------------------------------------------------------------------------
# Fixtures and helpers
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

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json: Any = None,
        data: Any = None,
        headers: Any = None,
    ) -> Any:
        verb = method.upper()
        self.calls.append(
            {"method": verb, "path": path, "params": params, "json": json}
        )
        queue = self.responses.get(verb) or []
        if not queue:
            raise AssertionError(f"unexpected {verb} {path}")
        return queue.pop(0)

    def get(self, path: str, *, params: Any = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self.request("POST", path, json=json, data=data)

    def patch(self, path: str, *, json: Any = None) -> Any:
        return self.request("PATCH", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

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
    code = module.run(
        _parse(module, group, *argv),
        config if config is not None else _config(),
        client=api,
        stdin=stdin if stdin is not None else io.StringIO(""),
        stdout=out,
        confirm=confirm,
    )
    return code, out.getvalue()


def _agent(**extra: Any) -> dict[str, Any]:
    base = {
        "id": AGENT_ID,
        "name": "code",
        "description": "Writes code",
        "content": "You are a coding agent.",
        "status": "active",
        "scope": "built-in",
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T10:00:00+00:00",
    }
    base.update(extra)
    return base


def _skill(**extra: Any) -> dict[str, Any]:
    base = {
        "id": SKILL_ID,
        "name": "self-dev-workflow",
        "description": "Procedures for editing Lucent itself",
        "content": "## Steps\n1. Orient",
        "status": "active",
        "scope": "built-in",
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T10:00:00+00:00",
    }
    base.update(extra)
    return base


def _workflow(**extra: Any) -> dict[str, Any]:
    base = {
        "id": WORKFLOW_ID,
        "title": "Nightly audit",
        "description": "Audit dependencies",
        "trigger_type": "schedule",
        "schedule_type": "interval",
        "cron_expression": "",
        "interval_seconds": 900,
        "enabled": True,
        "status": "active",
        "timezone": "UTC",
        "next_run_at": "2026-12-15T00:00:00+00:00",
        "last_run_at": "2026-12-14T23:45:00+00:00",
        "run_count": 3,
        "max_runs": None,
        "expires_at": None,
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T10:00:00+00:00",
        "actions": [
            {
                "action_type": "task",
                "title": "Audit dependency changes",
                "agent_type": "code",
                "sequence_order": 0,
            }
        ],
        "request_template": {"title": "{workflow_title}"},
        "review_instructions": "Record the report as a task output.",
        "runs": [],
    }
    base.update(extra)
    return base


def _agents_page(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "items": items,
        "total_count": len(items),
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }


def _active_catalog(*names: str) -> dict[str, Any]:
    return {
        "items": [{"name": name} for name in names],
        "total_count": len(names),
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "module"),
    [
        ("agent", agent_cmd),
        ("skill", skill_cmd),
        ("workflow", workflow_cmd),
        ("schedule", schedule_cmd),
    ],
)
def test_modules_follow_the_discovery_convention(name: str, module: Any) -> None:
    assert callable(module.add_parser)
    assert callable(module.run)
    assert COMMANDS[name] is module.run
    assert _PARSER_FACTORIES[name] is module.add_parser


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_agent_parser_defaults() -> None:
    args = _parse(agent_cmd, "agent", "list")
    assert args.agent_command == "list"
    assert args.limit == 25
    assert args.offset == 0
    assert args.grants is False
    assert args.status is None

    get = _parse(agent_cmd, "agent", "get", AGENT_ID)
    assert get.agent_id == AGENT_ID


def test_skill_parser_actions() -> None:
    search = _parse(skill_cmd, "skill", "search", "workflow")
    assert search.skill_command == "search"
    assert search.term == "workflow"

    listing = _parse(skill_cmd, "skill", "list", "--search", "audit")
    assert listing.search == "audit"


def test_workflow_create_requires_title_and_defaults_to_schedule() -> None:
    with pytest.raises(SystemExit):
        _parse(workflow_cmd, "workflow", "create")
    args = _parse(workflow_cmd, "workflow", "create", "--title", "T")
    assert args.trigger == "schedule"
    assert args.actions_file is None


def test_schedule_toggle_requires_a_state() -> None:
    with pytest.raises(SystemExit):
        _parse(schedule_cmd, "schedule", "toggle", SCHEDULE_ID)
    args = _parse(schedule_cmd, "schedule", "toggle", SCHEDULE_ID, "--disable")
    assert args.enable is False


# ---------------------------------------------------------------------------
# Cron validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "0 9 * * 1",
        "*/15 * * * *",
        "0 0 1,15 * *",
        "30 6 * * 0",
        "0 0 * * 7",
        "5/10 * * * *",
        "10-20 * * * *",
        "0 0 1-7 1-12 0-6",
    ],
)
def test_cron_accepts_valid_expressions(expression: str) -> None:
    assert workflow_cmd._validate_cron(expression) == expression


@pytest.mark.parametrize(
    "expression",
    [
        "0 9 * *",  # four fields
        "0 0 0 * * *",  # six fields (seconds)
        "60 * * * *",  # minute out of range
        "* 24 * * *",  # hour out of range
        "0 0 0 * *",  # day-of-month out of range
        "abc * * * *",  # non-numeric
        "*/0 * * * *",  # zero step
        "5-1 * * * *",  # backwards range
        "10-20/2 * * * *",  # range with step (server rejects this form)
        "0 0 * * MON",  # names are not supported by the server
    ],
)
def test_cron_rejects_invalid_expressions(expression: str) -> None:
    with pytest.raises(CliError) as excinfo:
        workflow_cmd._validate_cron(expression)
    assert excinfo.value.code == "invalid_cron"


@pytest.mark.parametrize(
    "secret",
    [
        "0123456789abcdefghijklmnopqrstuvwxyzABCDEF",
        "a-random-secret-with-32+characters-0001",
    ],
)
def test_webhook_secret_accepts_strong_values(secret: str) -> None:
    assert workflow_cmd._validate_webhook_secret(secret) == secret


@pytest.mark.parametrize(
    "secret",
    [
        "",
        "too-short-secret",
        "a" * 32,  # long enough, but one distinct character
        "ab" * 16,  # long enough, but two distinct characters
    ],
)
def test_webhook_secret_rejects_weak_values(secret: str) -> None:
    with pytest.raises(CliError) as excinfo:
        workflow_cmd._validate_webhook_secret(secret)
    assert excinfo.value.code == "invalid_webhook_secret"


def test_workflow_create_rejects_bad_cron_before_sending() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["create", "--title", "T", "--cron", "not a cron"],
            api=api,
        )
    assert excinfo.value.code == "invalid_cron"
    assert api.calls == []


def test_workflow_create_rejects_weak_webhook_secret_before_sending() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            [
                "create",
                "--title",
                "T",
                "--trigger",
                "webhook",
                "--webhook-secret",
                "short",
            ],
            api=api,
        )
    assert excinfo.value.code == "invalid_webhook_secret"
    assert api.calls == []


# ---------------------------------------------------------------------------
# Action JSON from file and stdin
# ---------------------------------------------------------------------------


def _actions() -> list[dict[str, Any]]:
    return [
        {"title": "First step", "agent_type": "code"},
        {
            "title": "Ask the operator",
            "action_type": "user_interaction",
            "interaction_type": "message",
        },
    ]


def _post_body(api: StubApi) -> dict[str, Any]:
    posts = [call for call in api.calls if call["method"] == "POST"]
    assert len(posts) == 1
    return posts[0]["json"]


def test_workflow_create_reads_actions_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "actions.json"
    path.write_text(json.dumps(_actions()), encoding="utf-8")
    api = StubApi(
        {"GET": [_active_catalog("code")], "POST": [_workflow(id=WORKFLOW_ID)]}
    )
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["create", "--title", "T", "--actions-file", str(path)],
        api=api,
    )
    assert code == 0
    body = _post_body(api)
    assert [action["title"] for action in body["actions"]] == [
        "First step",
        "Ask the operator",
    ]


def test_workflow_create_reads_actions_from_stdin() -> None:
    api = StubApi({"GET": [_active_catalog("code")], "POST": [_workflow()]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["create", "--title", "T", "--actions-file", "-"],
        api=api,
        stdin=io.StringIO(json.dumps(_actions())),
    )
    assert code == 0
    assert [action["title"] for action in _post_body(api)["actions"]] == [
        "First step",
        "Ask the operator",
    ]


def test_workflow_create_accepts_inline_actions_json() -> None:
    api = StubApi({"GET": [_active_catalog("code")], "POST": [_workflow()]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["create", "--title", "T", "--actions-json", json.dumps(_actions())],
        api=api,
    )
    assert code == 0
    assert len(_post_body(api)["actions"]) == 2


def test_workflow_create_rejects_an_action_without_a_title() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["create", "--title", "T", "--actions-json", '[{"agent_type": "code"}]'],
            api=api,
        )
    assert excinfo.value.code == "invalid_actions"
    assert api.calls == []


def test_workflow_create_rejects_unknown_agent_type() -> None:
    api = StubApi({"GET": [_active_catalog("code")]})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            [
                "create",
                "--title",
                "T",
                "--actions-json",
                '[{"title": "x", "agent_type": "not-a-real-agent"}]',
            ],
            api=api,
        )
    assert excinfo.value.code == "unknown_agent_type"
    assert all(call["method"] != "POST" for call in api.calls)


def test_workflow_create_reads_request_template_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "template.json"
    path.write_text('{"title": "{workflow_title}"}', encoding="utf-8")
    api = StubApi({"POST": [_workflow()]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["create", "--title", "T", "--request-template-file", str(path)],
        api=api,
    )
    assert code == 0
    assert _post_body(api)["request_template"] == {"title": "{workflow_title}"}


def test_workflow_create_rejects_invalid_json_file(tmp_path: Path) -> None:
    path = tmp_path / "actions.json"
    path.write_text("{not json", encoding="utf-8")
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["create", "--title", "T", "--actions-file", str(path)],
            api=api,
        )
    assert excinfo.value.code == "invalid_json"
    assert api.calls == []


# ---------------------------------------------------------------------------
# Secrets are never echoed
# ---------------------------------------------------------------------------


def test_workflow_get_strips_webhook_secret_material(
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = _workflow(
        trigger_type="webhook",
        webhook_secret="super-secret-value",
        webhook_secret_hash="deadbeefdeadbeef",
    )
    api = StubApi({"GET": [row]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["get", WORKFLOW_ID],
        api=api,
        config=_config(True),
    )
    assert code == 0
    document = json.loads(capsys.readouterr().out)
    workflow = document["data"]["workflow"]
    assert "webhook_secret" not in workflow
    assert "webhook_secret_hash" not in workflow
    assert workflow["webhook_secret_set"] is True
    assert "super-secret-value" not in json.dumps(document)
    assert "deadbeef" not in json.dumps(document)


def test_workflow_get_human_does_not_print_the_hash() -> None:
    row = _workflow(
        trigger_type="webhook",
        webhook_secret_hash="deadbeefdeadbeef",
        webhook_secret_set=True,
    )
    api = StubApi({"GET": [row]})
    code, out = _run(workflow_cmd, "workflow", ["get", WORKFLOW_ID], api=api)
    assert code == 0
    assert "secret configured" in out
    assert "deadbeef" not in out


def test_workflow_create_never_echoes_the_secret(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "0123456789abcdefghijklmnopqrstuvwxyzABCDEF"
    api = StubApi({"POST": [_workflow(trigger_type="webhook")]})
    code, out = _run(
        workflow_cmd,
        "workflow",
        [
            "create",
            "--title",
            "Hook",
            "--trigger",
            "webhook",
            "--webhook-secret",
            secret,
        ],
        api=api,
        config=_config(True),
    )
    assert code == 0
    assert secret not in capsys.readouterr().out
    assert _post_body(api)["webhook_secret"] == secret
    assert secret not in out


# ---------------------------------------------------------------------------
# Hard-delete confirmation gate
# ---------------------------------------------------------------------------


def test_workflow_delete_refuses_without_a_terminal_or_yes() -> None:
    api = StubApi({"GET": [_workflow(run_count=3)]})
    with pytest.raises(CliError) as excinfo:
        _run(workflow_cmd, "workflow", ["delete", WORKFLOW_ID], api=api)
    assert excinfo.value.code == "confirmation_required"
    assert all(call["method"] != "DELETE" for call in api.calls)


def test_workflow_delete_names_what_is_destroyed_and_honors_a_decline() -> None:
    questions: list[str] = []
    api = StubApi({"GET": [_workflow(run_count=3)]})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["delete", WORKFLOW_ID],
            api=api,
            stdin=FakeTTY("n\n"),
            confirm=lambda question: questions.append(question) or False,
        )
    assert excinfo.value.code == "cancelled"
    assert "Nightly audit" in questions[0]
    assert "3 recorded run(s)" in questions[0]
    assert all(call["method"] != "DELETE" for call in api.calls)


def test_workflow_delete_with_yes_calls_delete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi({"GET": [_workflow(run_count=3)], "DELETE": [{"deleted": True}]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["delete", WORKFLOW_ID, "--yes"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    deletes = [call for call in api.calls if call["method"] == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0]["path"] == f"/api/schedules/{WORKFLOW_ID}"
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["deleted"] is True
    assert data["title"] == "Nightly audit"
    assert data["run_count"] == 3


# ---------------------------------------------------------------------------
# Toggle gating
# ---------------------------------------------------------------------------


def test_workflow_toggle_requires_confirmation() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["toggle", WORKFLOW_ID, "--disable"],
            api=api,
        )
    assert excinfo.value.code == "confirmation_required"
    assert api.calls == []


def test_workflow_toggle_with_yes_posts_the_new_state(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi({"POST": [_workflow(enabled=False, status="paused")]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["toggle", WORKFLOW_ID, "--disable", "--yes"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    assert api.calls[-1]["path"] == f"/api/schedules/{WORKFLOW_ID}/toggle"
    assert api.calls[-1]["json"] == {"enabled": False}
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["enabled"] is False
    assert data["requested_enabled"] is False


def test_schedule_toggle_posts_the_new_state() -> None:
    api = StubApi({"POST": [_workflow(enabled=True, status="active")]})
    code, out = _run(
        schedule_cmd,
        "schedule",
        ["toggle", SCHEDULE_ID, "--enable", "--yes"],
        api=api,
    )
    assert code == 0
    assert api.calls[-1]["json"] == {"enabled": True}
    assert "enabled" in out


# ---------------------------------------------------------------------------
# list / get JSON and human rendering
# ---------------------------------------------------------------------------


def test_agent_list_json(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi({"GET": [_agents_page([_agent()])]})
    code, _ = _run(
        agent_cmd, "agent", ["list"], api=api, config=_config(True)
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "list"
    assert data["items"][0]["name"] == "code"
    assert data["total_count"] == 1
    assert api.calls[0]["params"] == {"limit": 25, "offset": 0}


def test_agent_get_json(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi({"GET": [_agent(skill_names=["tooling"], tool_names=["grep"])]})
    code, _ = _run(
        agent_cmd, "agent", ["get", AGENT_ID], api=api, config=_config(True)
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "get"
    assert data["agent"]["skill_names"] == ["tooling"]


def test_agent_list_grants_enriches_each_row(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi(
        {
            "GET": [
                _agents_page([_agent()]),
                _agent(skill_names=["tooling"], tool_names=["grep"]),
            ]
        }
    )
    code, _ = _run(
        agent_cmd,
        "agent",
        ["list", "--grants"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["grants_included"] is True
    assert data["items"][0]["grants"]["skills"] == ["tooling"]
    assert data["items"][0]["grants"]["tools"] == ["grep"]


def test_agent_get_human_shows_content_and_grants() -> None:
    api = StubApi({"GET": [_agent(skill_names=["tooling"])]})
    code, out = _run(agent_cmd, "agent", ["get", AGENT_ID], api=api)
    assert code == 0
    assert "You are a coding agent." in out
    assert "skills: tooling" in out
    assert "\x1b[" not in out


def test_skill_search_passes_the_query(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi(
        {
            "GET": [
                {
                    "items": [_skill()],
                    "total_count": 1,
                    "offset": 0,
                    "limit": 25,
                    "has_more": False,
                }
            ]
        }
    )
    code, _ = _run(
        skill_cmd,
        "skill",
        ["search", "workflow"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    assert api.calls[0]["params"] == {"search": "workflow"}
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "search"
    assert data["query"] == "workflow"


def test_skill_get_human_shows_full_content() -> None:
    api = StubApi({"GET": [_skill()]})
    code, out = _run(skill_cmd, "skill", ["get", SKILL_ID], api=api)
    assert code == 0
    assert "## Steps" in out
    assert "\x1b[" not in out


def test_workflow_list_json(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi({"GET": [_workflow(), _workflow(), _workflow()]})
    # The route returns one page; the stub returns a page envelope.
    api.responses["GET"].clear()
    api.responses["GET"].append(_agents_page([_workflow()]))
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["list", "--trigger-type", "schedule"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    assert api.calls[0]["params"] == {"trigger_type": "schedule"}
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "list"
    assert data["items"][0]["title"] == "Nightly audit"


def test_workflow_get_json_wraps_the_workflow(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi({"GET": [_workflow()]})
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["get", WORKFLOW_ID],
        api=api,
        config=_config(True),
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "get"
    assert data["workflow"]["id"] == WORKFLOW_ID


def test_schedule_get_renders_run_history() -> None:
    runs = [
        {
            "created_at": "2026-12-14T23:45:00+00:00",
            "status": "completed",
            "request_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
            "result": "recorded 3 updates",
            "error": None,
        },
        {
            "created_at": "2026-12-14T23:00:00+00:00",
            "status": "failed",
            "request_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
            "result": None,
            "error": "provider timed out",
        },
    ]
    api = StubApi({"GET": [_workflow(id=SCHEDULE_ID, runs=runs)]})
    code, out = _run(schedule_cmd, "schedule", ["get", SCHEDULE_ID], api=api)
    assert code == 0
    assert "run history (2)" in out
    assert "completed" in out
    assert "failed" in out
    assert "provider timed out" in out
    assert "recorded 3 updates" in out
    assert api.calls[0]["path"] == f"/api/schedules/{SCHEDULE_ID}"
    assert "\x1b[" not in out


def test_schedule_get_json_strips_secret_material(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi(
        {"GET": [_workflow(id=SCHEDULE_ID, webhook_secret_hash="deadbeef")]}
    )
    code, _ = _run(
        schedule_cmd,
        "schedule",
        ["get", SCHEDULE_ID],
        api=api,
        config=_config(True),
    )
    assert code == 0
    text = capsys.readouterr().out
    data = json.loads(text)["data"]
    assert data["schedule"]["webhook_secret_set"] is True
    assert "webhook_secret_hash" not in data["schedule"]
    assert "deadbeef" not in text


def test_schedule_list_passes_filters_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    api = StubApi({"GET": [_agents_page([_workflow(id=SCHEDULE_ID)])]})
    code, _ = _run(
        schedule_cmd,
        "schedule",
        ["list", "--status", "active", "--no-enabled"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    assert api.calls[0]["params"] == {"status": "active", "enabled": False}
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "list"


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def test_workflow_update_sends_only_changed_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    existing = _workflow(schedule_type="interval", interval_seconds=900)
    api = StubApi(
        {
            "GET": [existing],
            "PUT": [_workflow(interval_seconds=120)],
        }
    )
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["update", WORKFLOW_ID, "--interval", "120"],
        api=api,
        config=_config(True),
    )
    assert code == 0
    puts = [call for call in api.calls if call["method"] == "PUT"]
    assert len(puts) == 1
    assert puts[0]["path"] == f"/api/schedules/{WORKFLOW_ID}"
    assert puts[0]["json"] == {"interval_seconds": 120}
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["updated_fields"] == ["interval_seconds"]
    assert data["webhook_secret_rotated"] is False


def test_workflow_update_refuses_to_change_schedule_type() -> None:
    api = StubApi({"GET": [_workflow(schedule_type="interval")]})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["update", WORKFLOW_ID, "--schedule-type", "cron", "--cron", "0 0 * * *"],
            api=api,
        )
    assert excinfo.value.code == "unsupported_update"
    assert all(call["method"] != "PUT" for call in api.calls)


def test_workflow_update_refuses_switching_a_non_schedule_to_schedule() -> None:
    api = StubApi(
        {"GET": [_workflow(trigger_type="webhook", schedule_type="webhook")]}
    )
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["update", WORKFLOW_ID, "--trigger", "schedule"],
            api=api,
        )
    assert excinfo.value.code == "unsupported_update"
    assert all(call["method"] != "PUT" for call in api.calls)


def test_workflow_update_refuses_a_timezone_change() -> None:
    api = StubApi({"GET": [_workflow()]})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["update", WORKFLOW_ID, "--timezone", "US/Eastern"],
            api=api,
        )
    assert excinfo.value.code == "unsupported_update"
    assert all(call["method"] != "PUT" for call in api.calls)


def test_workflow_update_to_webhook_needs_a_secret() -> None:
    api = StubApi({"GET": [_workflow(trigger_type="schedule")]})
    with pytest.raises(CliError) as excinfo:
        _run(
            workflow_cmd,
            "workflow",
            ["update", WORKFLOW_ID, "--trigger", "webhook"],
            api=api,
        )
    assert excinfo.value.code == "invalid_webhook_secret"
    assert all(call["method"] != "PUT" for call in api.calls)


def test_workflow_update_can_rotate_a_webhook_secret_without_echoing_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "0123456789abcdefghijklmnopqrstuvwxyzABCDEF"
    existing = _workflow(trigger_type="webhook", webhook_secret_hash="old")
    api = StubApi(
        {"GET": [existing], "PUT": [_workflow(trigger_type="webhook")]}
    )
    code, _ = _run(
        workflow_cmd,
        "workflow",
        ["update", WORKFLOW_ID, "--webhook-secret", secret],
        api=api,
        config=_config(True),
    )
    assert code == 0
    text = capsys.readouterr().out
    assert secret not in text
    puts = [call for call in api.calls if call["method"] == "PUT"]
    assert puts[0]["json"] == {"webhook_secret": secret}
    data = json.loads(text)["data"]
    assert data["webhook_secret_rotated"] is True


def test_workflow_update_requires_at_least_one_field() -> None:
    api = StubApi({"GET": [_workflow()]})
    with pytest.raises(CliError) as excinfo:
        _run(workflow_cmd, "workflow", ["update", WORKFLOW_ID], api=api)
    assert excinfo.value.code == "invalid_argument"
    assert all(call["method"] != "PUT" for call in api.calls)


# ---------------------------------------------------------------------------
# Non-TTY output never contains ANSI escapes
# ---------------------------------------------------------------------------


def test_all_human_views_are_ansi_free() -> None:
    views = [
        (agent_cmd, "agent", ["list"], {"GET": [_agents_page([_agent()])]}),
        (skill_cmd, "skill", ["list"], {"GET": [_agents_page([_skill()])]}),
        (
            workflow_cmd,
            "workflow",
            ["list"],
            {"GET": [_agents_page([_workflow()])]},
        ),
        (
            schedule_cmd,
            "schedule",
            ["list"],
            {"GET": [_agents_page([_workflow()])]},
        ),
    ]
    for module, group, argv, responses in views:
        code, out = _run(module, group, argv, api=StubApi(responses))
        assert code == 0
        assert "\x1b[" not in out


def test_workflow_create_human_output_is_ansi_free() -> None:
    api = StubApi({"POST": [_workflow()]})
    code, out = _run(
        workflow_cmd,
        "workflow",
        ["create", "--title", "Nightly audit", "--interval", "900"],
        api=api,
    )
    assert code == 0
    assert "Created workflow" in out
    assert "\x1b[" not in out
    assert api.calls[-1]["json"]["interval_seconds"] == 900
