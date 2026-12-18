"""Tests for the durable-work CLI surface.

Covers ``request``, ``task``, ``activity``, ``handoff``, and ``file``:

* each module follows the auto-discovery convention (``add_parser`` + ``run``)
  and is wired into ``lucent.cli.main.COMMANDS``;
* argument parsing for every action;
* the confirmation gate on every state-changing action (cancel/retry/resolve/
  edit/project) — refusal without a terminal, decline, and ``--yes``;
* the failed-task debugging view, including the failure reason and the
  remaining rework budget rendered prominently;
* binary-file refusal for ``file read`` (both by media type and by bytes);
* the ``--json`` envelope for list and get on requests and tasks;
* zero ANSI escapes in non-TTY output.

The HTTP layer is mocked: most command tests drive a recording stub, while
``file read``/``export`` drive a real :class:`ApiClient` through
``httpx.MockTransport`` because raw content deliberately bypasses the JSON
decoder.
"""

from __future__ import annotations

import argparse
import io
import json
from typing import Any

import httpx
import pytest

from lucent.cli.client import ApiClient
from lucent.cli.commands import activity as activity_cmd
from lucent.cli.commands import file as file_cmd
from lucent.cli.commands import handoff as handoff_cmd
from lucent.cli.commands import request as request_cmd
from lucent.cli.commands import task as task_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import _PARSER_FACTORIES, COMMANDS

REQUEST_ID = "11111111-1111-4111-8111-111111111111"
TASK_ID = "22222222-2222-4222-8222-222222222222"
HANDOFF_ID = "33333333-3333-4333-8333-333333333333"
FILE_ID = "44444444-4444-4444-8444-444444444444"
PROJECT_ID = "55555555-5555-4555-8555-555555555555"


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
    code = module.run(
        _parse(module, group, *argv),
        config if config is not None else _config(),
        client=api,
        stdin=stdin if stdin is not None else io.StringIO(""),
        stdout=out,
        confirm=confirm,
    )
    return code, out.getvalue()


def _run_activity(
    argv: list[str], *, api: Any, config: CliConfig | None = None
) -> tuple[int, str]:
    out = io.StringIO()
    code = activity_cmd.run(
        _parse(activity_cmd, "activity", *argv),
        config if config is not None else _config(),
        client=api,
        stdout=out,
    )
    return code, out.getvalue()


def _file_api(
    metadata: dict[str, Any], content: bytes, content_type: str = "text/plain"
) -> ApiClient:
    """A real ApiClient whose transport serves metadata JSON and raw content."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/content"):
            return httpx.Response(
                200, content=content, headers={"content-type": content_type}
            )
        return httpx.Response(200, json=metadata)

    return ApiClient(_config(), transport=httpx.MockTransport(handler))


def _request_row(**extra: Any) -> dict[str, Any]:
    base = {
        "id": REQUEST_ID,
        "title": "Audit the auth module",
        "description": "Look for timing attacks",
        "status": "in_progress",
        "source": "user",
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T11:00:00+00:00",
        "task_count": 4,
        "tasks_completed": 2,
        "tasks_running": 1,
        "tasks_failed": 1,
        "review_count": 1,
        "max_reviews": 3,
    }
    base.update(extra)
    return base


def _task(**extra: Any) -> dict[str, Any]:
    base = {
        "id": TASK_ID,
        "request_id": REQUEST_ID,
        "title": "Security review",
        "description": "Check auth.py",
        "status": "failed",
        "sequence_order": 0,
        "agent_type": "code",
        "model": "some-model",
        "error": "the provider timed out",
        "result": None,
        "result_structured": None,
        "result_summary": None,
        "validation_status": "not_applicable",
        "created_at": "2026-12-01T10:01:00+00:00",
        "updated_at": "2026-12-01T10:09:00+00:00",
        "completed_at": None,
    }
    base.update(extra)
    return base


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "module"),
    [
        ("request", request_cmd),
        ("task", task_cmd),
        ("activity", activity_cmd),
        ("handoff", handoff_cmd),
        ("file", file_cmd),
    ],
)
def test_modules_follow_the_discovery_convention(name: str, module: Any) -> None:
    assert callable(module.add_parser)
    assert callable(module.run)
    assert COMMANDS[name] is module.run
    assert _PARSER_FACTORIES[name] is module.add_parser


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def test_request_parser_defaults_and_actions() -> None:
    args = _parse(request_cmd, "request", "list")
    assert args.request_command == "list"
    assert args.limit == 25
    assert args.offset == 0
    assert args.status is None

    get = _parse(request_cmd, "request", "get", REQUEST_ID)
    assert get.request_command == "get"
    assert get.watch is False
    assert get.interval == 5.0

    create = _parse(request_cmd, "request", "create", "--title", "Do a thing")
    assert create.request_command == "create"
    assert create.title == "Do a thing"
    assert create.source == "user"

    cancel = _parse(request_cmd, "request", "cancel", REQUEST_ID)
    assert cancel.request_command == "cancel"
    assert cancel.yes is False


def test_task_parser_requires_request_for_get() -> None:
    args = _parse(task_cmd, "task", "list", REQUEST_ID, "--status", "failed")
    assert args.task_command == "list"
    assert args.request_id == REQUEST_ID
    assert args.status == "failed"

    get = _parse(task_cmd, "task", "get", TASK_ID, "--request", REQUEST_ID)
    assert get.task_command == "get"
    assert get.task_id == TASK_ID
    assert get.request_id == REQUEST_ID

    with pytest.raises(SystemExit) as excinfo:
        _parse(task_cmd, "task", "get", TASK_ID)
    assert excinfo.value.code == 2


def test_activity_parser_defaults() -> None:
    args = _parse(activity_cmd, "activity")
    assert args.command == "activity"
    assert args.limit == 25
    assert args.offset == 0


def test_handoff_parser_actions() -> None:
    listed = _parse(handoff_cmd, "handoff", "list", "--include-resolved")
    assert listed.handoff_command == "list"
    assert listed.include_resolved is True

    got = _parse(handoff_cmd, "handoff", "get", HANDOFF_ID)
    assert got.handoff_command == "get"
    assert got.handoff_id == HANDOFF_ID

    resolved = _parse(handoff_cmd, "handoff", "resolve", HANDOFF_ID, "--note", "done")
    assert resolved.handoff_command == "resolve"
    assert resolved.note == "done"
    assert resolved.yes is False


def test_file_parser_actions() -> None:
    listed = _parse(file_cmd, "file", "list", "--project", PROJECT_ID)
    assert listed.file_command == "list"
    assert listed.project == PROJECT_ID

    read = _parse(file_cmd, "file", "read", FILE_ID)
    assert read.file_command == "read"
    assert read.file_id == FILE_ID

    edited = _parse(file_cmd, "file", "edit", FILE_ID, "--content", "new")
    assert edited.file_command == "edit"
    assert edited.content == "new"

    projected = _parse(
        file_cmd,
        "file",
        "project",
        "--file-id",
        FILE_ID,
        "--project-id",
        PROJECT_ID,
    )
    assert projected.file_command == "project"
    assert projected.file_ids == [FILE_ID]
    assert projected.project_id == PROJECT_ID


@pytest.mark.parametrize(
    "argv",
    [
        ["file", "list", "--limit", "0"],
        ["file", "list", "--offset", "-1"],
        ["request", "list", "--limit", "1000"],
        ["handoff", "list", "--limit", "0"],
        ["request", "get", REQUEST_ID, "--interval", "0"],
    ],
)
def test_invalid_arguments_are_usage_errors(argv: list[str]) -> None:
    module = {
        "file": file_cmd,
        "request": request_cmd,
        "handoff": handoff_cmd,
    }[argv[0]]
    with pytest.raises(SystemExit) as excinfo:
        _parser(module).parse_args(argv)
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# Confirmation gate
# ---------------------------------------------------------------------------


def test_request_cancel_refuses_without_terminal_or_yes() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(request_cmd, "request", ["cancel", REQUEST_ID], api=api)
    assert excinfo.value.code == "confirmation_required"
    assert "--yes" in str(excinfo.value)
    assert api.calls == []


def test_request_cancel_declined_makes_no_request() -> None:
    api = StubApi({})
    questions: list[str] = []
    with pytest.raises(CliError) as excinfo:
        _run(
            request_cmd,
            "request",
            ["cancel", REQUEST_ID],
            api=api,
            confirm=lambda question: questions.append(question) or False,
        )
    assert excinfo.value.code == "cancelled"
    assert "Cancel request" in questions[0]
    assert api.calls == []


def test_request_cancel_yes_patches_status() -> None:
    api = StubApi({"PATCH": [{"id": REQUEST_ID, "status": "cancelled"}]})
    code, out = _run(request_cmd, "request", ["cancel", REQUEST_ID, "--yes"], api=api)
    assert code == 0
    assert api.calls[0]["method"] == "PATCH"
    assert api.calls[0]["path"] == f"/api/requests/{REQUEST_ID}/status"
    assert api.calls[0]["json"] == {"status": "cancelled"}
    assert "Cancelled request" in out


def test_task_retry_states_what_it_does_and_requires_confirmation() -> None:
    api = StubApi({"POST": [{"id": TASK_ID, "status": "pending"}]})
    questions: list[str] = []
    code, out = _run(
        task_cmd,
        "task",
        ["retry", TASK_ID],
        api=api,
        confirm=lambda question: questions.append(question) or True,
    )
    assert code == 0
    assert "Retry task" in questions[0]
    assert "clears its previous result" in questions[0]
    assert api.calls[0]["path"] == f"/api/requests/tasks/{TASK_ID}/retry"
    assert "Requeued task" in out


def test_task_retry_refuses_without_terminal_or_yes() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(task_cmd, "task", ["retry", TASK_ID], api=api)
    assert excinfo.value.code == "confirmation_required"
    assert api.calls == []


def test_handoff_resolve_requires_confirmation_and_posts_note() -> None:
    api = StubApi({"POST": [{"id": HANDOFF_ID, "status": "resolved"}]})
    questions: list[str] = []
    code, out = _run(
        handoff_cmd,
        "handoff",
        ["resolve", HANDOFF_ID, "--note", "handled"],
        api=api,
        confirm=lambda question: questions.append(question) or True,
    )
    assert code == 0
    assert "Resolve handoff" in questions[0]
    assert api.calls[0]["path"] == f"/api/handoffs/{HANDOFF_ID}/resolve"
    assert api.calls[0]["json"] == {"note": "handled"}
    assert "Resolved handoff" in out


def test_file_edit_requires_confirmation_and_patches() -> None:
    metadata = {"id": FILE_ID, "filename": "notes.txt", "mime_type": "text/plain"}
    api = StubApi(
        {
            "GET": [metadata],
            "PATCH": [{"id": FILE_ID, "current_revision": 2}],
        }
    )
    questions: list[str] = []
    code, out = _run(
        file_cmd,
        "file",
        ["edit", FILE_ID, "--content", "new body", "--summary", "tweak"],
        api=api,
        confirm=lambda question: questions.append(question) or True,
    )
    assert code == 0
    assert "Edit file" in questions[0]
    assert api.calls[0]["path"] == f"/api/files/{FILE_ID}"
    assert api.calls[1]["method"] == "PATCH"
    assert api.calls[1]["json"] == {
        "content": "new body",
        "content_encoding": "utf-8",
        "change_summary": "tweak",
    }
    assert "revision 2" in out


def test_file_edit_refuses_without_terminal_or_yes() -> None:
    metadata = {"id": FILE_ID, "filename": "notes.txt", "mime_type": "text/plain"}
    api = StubApi({"GET": [metadata]})
    with pytest.raises(CliError) as excinfo:
        _run(
            file_cmd,
            "file",
            ["edit", FILE_ID, "--content", "new body"],
            api=api,
        )
    assert excinfo.value.code == "confirmation_required"
    assert not any(call["method"] == "PATCH" for call in api.calls)


def test_file_project_confirms_and_posts_file_ids() -> None:
    api = StubApi({"POST": [{"project_id": PROJECT_ID, "moved": 1, "requested": 1}]})
    questions: list[str] = []
    code, out = _run(
        file_cmd,
        "file",
        ["project", "--file-id", FILE_ID, "--project-id", PROJECT_ID],
        api=api,
        confirm=lambda question: questions.append(question) or True,
    )
    assert code == 0
    assert "File 1 file(s) into project" in questions[0]
    assert api.calls[0]["path"] == f"/api/projects/{PROJECT_ID}/files"
    assert api.calls[0]["json"] == {"file_ids": [FILE_ID]}
    assert "Filed 1 of 1" in out


# ---------------------------------------------------------------------------
# Failed-task detail rendering
# ---------------------------------------------------------------------------


def _task_get_setup(**task_extra: Any) -> StubApi:
    request = _request_row(status="failed", tasks=[_task(**task_extra)])
    events = {
        "items": [
            {
                "created_at": "2026-12-01T10:02:00+00:00",
                "event_type": "failed",
                "detail": "provider error",
            }
        ],
        "total_count": 1,
        "offset": 0,
        "limit": 200,
        "has_more": False,
    }
    memories = {
        "items": [
            {
                "memory_id": "mem-1",
                "relation": "read",
                "memory_type": "technical",
                "content": "auth uses constant-time compare",
            }
        ],
        "total_count": 1,
    }
    return StubApi({"GET": [request, events, memories]})


def test_task_get_surfaces_failure_reason_and_rework_budget_first() -> None:
    api = _task_get_setup()
    code, out = _run(
        task_cmd,
        "task",
        ["get", TASK_ID, "--request", REQUEST_ID],
        api=api,
    )
    assert code == 0
    stripped = out.lstrip()
    assert stripped.startswith("!! FAILED TASK")
    assert "reason: the provider timed out" in out
    assert "2 of 3 reviews remaining" in out
    assert f"lucent-cli task retry {TASK_ID}" in out
    assert "timeline (1 events):" in out
    assert "constant-time compare" in out
    # The failure banner must lead the block, not trail it.
    assert out.index("!! FAILED TASK") < out.index("id:")


def test_task_get_json_reports_failure_and_rework(capsys: pytest.CaptureFixture[str]) -> None:
    api = _task_get_setup()
    code, human = _run(
        task_cmd,
        "task",
        ["get", TASK_ID, "--request", REQUEST_ID],
        api=api,
        config=_config(True),
    )
    assert code == 0
    assert human == ""
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "task"
    data = payload["data"]
    assert data["action"] == "get"
    assert data["task"]["id"] == TASK_ID
    assert data["failed"] is True
    assert data["failure_reason"] == "the provider timed out"
    assert data["rework"] == {"reviews_used": 1, "max_reviews": 3, "remaining": 2}
    assert data["events"][0]["event_type"] == "failed"
    assert data["memories"][0]["memory_id"] == "mem-1"


def test_task_get_unknown_task_is_a_clean_error() -> None:
    request = _request_row(tasks=[])
    api = StubApi({"GET": [request]})
    with pytest.raises(CliError) as excinfo:
        _run(task_cmd, "task", ["get", TASK_ID, "--request", REQUEST_ID], api=api)
    assert excinfo.value.code == "not_found"
    assert "task list" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Binary-file refusal
# ---------------------------------------------------------------------------


def test_file_read_refuses_binary_media_type() -> None:
    metadata = {"id": FILE_ID, "filename": "image.png", "mime_type": "image/png"}
    api = _file_api(metadata, b"\x89PNG\r\n\x1a\n", "image/png")
    out = io.StringIO()
    with pytest.raises(CliError) as excinfo:
        file_cmd.run(
            _parse(file_cmd, "file", "read", FILE_ID),
            _config(),
            client=api,
            stdout=out,
        )
    assert excinfo.value.code == "binary_content"
    assert "Refusing to print" in str(excinfo.value)
    assert "file export" in str(excinfo.value)
    assert out.getvalue() == ""
    api.close()


def test_file_read_refuses_undecodable_bytes_even_when_mime_says_text() -> None:
    metadata = {"id": FILE_ID, "filename": "weird.txt", "mime_type": "text/plain"}
    api = _file_api(metadata, b"ok\x00\xff\xfe", "text/plain")
    out = io.StringIO()
    with pytest.raises(CliError) as excinfo:
        file_cmd.run(
            _parse(file_cmd, "file", "read", FILE_ID),
            _config(),
            client=api,
            stdout=out,
        )
    assert excinfo.value.code == "binary_content"
    assert out.getvalue() == ""
    api.close()


def test_file_read_prints_text_content() -> None:
    metadata = {"id": FILE_ID, "filename": "notes.txt", "mime_type": "text/plain"}
    api = _file_api(metadata, b"hello\nworld\n", "text/plain")
    out = io.StringIO()
    code = file_cmd.run(
        _parse(file_cmd, "file", "read", FILE_ID),
        _config(),
        client=api,
        stdout=out,
    )
    assert code == 0
    assert out.getvalue() == "hello\nworld\n"
    api.close()


def test_file_export_writes_bytes_to_a_path(tmp_path: Any) -> None:
    metadata = {"id": FILE_ID, "filename": "image.png", "mime_type": "image/png"}
    api = _file_api(metadata, b"\x89PNG\r\n\x1a\n", "image/png")
    target = tmp_path / "out.png"
    out = io.StringIO()
    code = file_cmd.run(
        _parse(file_cmd, "file", "export", FILE_ID, "--output", str(target)),
        _config(),
        client=api,
        stdout=out,
    )
    assert code == 0
    assert target.read_bytes() == b"\x89PNG\r\n\x1a\n"
    assert "Exported image.png" in out.getvalue()
    api.close()


# ---------------------------------------------------------------------------
# JSON output for list and get
# ---------------------------------------------------------------------------


def test_request_list_json_uses_the_pagination_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "items": [_request_row()],
        "total_count": 9,
        "offset": 0,
        "limit": 25,
        "has_more": True,
    }
    api = StubApi({"GET": [payload]})
    code, human = _run(
        request_cmd, "request", ["list"], api=api, config=_config(True)
    )
    assert code == 0
    assert human == ""
    document = json.loads(capsys.readouterr().out)
    assert document["command"] == "request"
    data = document["data"]
    assert set(data) == {
        "action",
        "items",
        "total_count",
        "offset",
        "limit",
        "has_more",
    }
    assert data["action"] == "list"
    assert data["total_count"] == 9
    assert data["has_more"] is True
    assert data["items"][0]["id"] == REQUEST_ID


def test_request_get_json_wraps_the_request(capsys: pytest.CaptureFixture[str]) -> None:
    request = _request_row(status="completed", tasks=[])
    api = StubApi({"GET": [request]})
    code, _ = _run(
        request_cmd,
        "request",
        ["get", REQUEST_ID],
        api=api,
        config=_config(True),
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "get"
    assert data["request"]["id"] == REQUEST_ID
    assert data["request"]["status"] == "completed"


def test_task_list_json_uses_the_pagination_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "items": [_task()],
        "total_count": 1,
        "offset": 0,
        "limit": 100,
        "has_more": False,
    }
    api = StubApi({"GET": [payload]})
    code, _ = _run(
        task_cmd,
        "task",
        ["list", REQUEST_ID],
        api=api,
        config=_config(True),
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "list"
    assert data["request_id"] == REQUEST_ID
    assert data["items"][0]["id"] == TASK_ID
    assert data["has_more"] is False


def test_request_list_human_shows_task_summary_and_no_ansi() -> None:
    payload = {
        "items": [_request_row()],
        "total_count": 1,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    api = StubApi({"GET": [payload]})
    code, out = _run(request_cmd, "request", ["list"], api=api)
    assert code == 0
    assert "4 total · 0 pending/planned · 1 running · 2 completed · 1 failed" in out
    assert "Still in progress" not in out  # this is the list, not get
    assert "\x1b[" not in out


def test_request_get_in_progress_points_at_watch_without_polling() -> None:
    request = _request_row(status="in_progress", tasks=[])
    api = StubApi({"GET": [request]})
    code, out = _run(request_cmd, "request", ["get", REQUEST_ID], api=api)
    assert code == 0
    assert "Still in progress. Watch it with:" in out
    assert f"lucent-cli request get {REQUEST_ID} --watch" in out
    # Only the initial fetch happened; the command did not poll.
    assert len(api.calls) == 1


def test_request_watch_with_json_is_a_usage_error() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        _run(
            request_cmd,
            "request",
            ["get", REQUEST_ID, "--watch"],
            api=api,
            config=_config(True),
        )
    assert excinfo.value.code == "usage"
    assert api.calls == []


# ---------------------------------------------------------------------------
# create / activity / handoff / file list
# ---------------------------------------------------------------------------


def test_request_create_posts_request_then_each_planned_task() -> None:
    created_request = _request_row(id=REQUEST_ID, status="pending")
    task_one = _task(id="t1", title="Step one", status="pending")
    task_two = _task(id="t2", title="Step two", status="pending")
    api = StubApi({"POST": [created_request, task_one, task_two]})
    plan = json.dumps([{"title": "Step one"}, {"title": "Step two"}])

    code, out = _run(
        request_cmd,
        "request",
        [
            "create",
            "--title",
            "Ship it",
            "--description",
            "Do the work",
            "--task-plan",
            plan,
        ],
        api=api,
    )
    assert code == 0
    assert api.calls[0]["path"] == "/api/requests"
    assert api.calls[0]["json"] == {
        "title": "Ship it",
        "source": "user",
        "description": "Do the work",
    }
    assert api.calls[1]["path"] == f"/api/requests/{REQUEST_ID}/tasks"
    assert api.calls[1]["json"] == {"title": "Step one"}
    assert api.calls[2]["json"] == {"title": "Step two"}
    assert "Created request" in out
    assert "tasks: 2 created" in out


def test_request_create_defaults_source_to_user() -> None:
    created = _request_row(id=REQUEST_ID, status="pending")
    api = StubApi({"POST": [created]})
    code, _ = _run(
        request_cmd, "request", ["create", "--title", "T"], api=api
    )
    assert code == 0
    assert api.calls[0]["json"] == {"title": "T", "source": "user"}


def test_activity_reads_summary_and_active_and_renders_human() -> None:
    summary = {
        "requests": {"total": 10, "active": 3, "pending": 2, "completed": 5},
        "tasks": {"total": 20, "running": 2, "queued": 4, "completed": 14},
    }
    active = {
        "items": [
            {
                "id": REQUEST_ID,
                "title": "Audit the auth module",
                "status": "in_progress",
                "source": "user",
                "created_at": "2026-12-01T10:00:00+00:00",
                "tasks_pending": 1,
                "tasks_planned": 0,
                "tasks_running": 1,
                "tasks_completed": 2,
                "tasks_failed": 0,
                "tasks_total": 4,
            }
        ],
        "total_count": 1,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    api = StubApi({"GET": [summary, active]})
    code, out = _run_activity([], api=api)
    assert code == 0
    assert api.calls[0]["path"] == "/api/requests/summary"
    assert api.calls[1]["path"] == "/api/requests/active"
    assert "Work overview" in out
    assert "10 total · 3 active · 2 pending · 5 completed" in out
    assert "4 total · 1 pending/planned · 1 running · 2 completed · 0 failed" in out
    assert "\x1b[" not in out


def test_activity_json_uses_the_pagination_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summary = {"requests": {"total": 0}, "tasks": {"total": 0}}
    active = {
        "items": [],
        "total_count": 0,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    api = StubApi({"GET": [summary, active]})
    code, _ = _run_activity([], api=api, config=_config(True))
    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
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


def test_handoff_get_renders_thread_references_and_messages() -> None:
    handoff = {
        "id": HANDOFF_ID,
        "title": "Need a target",
        "status": "waiting_on_user",
        "interaction_type": "clarification",
        "source": "workflow",
        "requires_response": True,
        "response_prompt": "Which environment?",
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-01T10:05:00+00:00",
        "body": "Pick a deploy target.",
        "references": [
            {"reference_type": "request", "reference_id": REQUEST_ID, "label": "Deployment"},
        ],
        "messages": [
            {
                "sender_type": "daemon",
                "body": "Which environment should this deploy to?",
                "created_at": "2026-12-01T10:00:00+00:00",
            }
        ],
    }
    api = StubApi({"GET": [handoff]})
    code, out = _run(handoff_cmd, "handoff", ["get", HANDOFF_ID], api=api)
    assert code == 0
    assert api.calls[0]["path"] == f"/api/handoffs/{HANDOFF_ID}"
    assert "Need a target" in out
    assert "references (1):" in out
    assert "Deployment" in out
    assert "thread (1 messages):" in out
    assert "daemon: Which environment" in out


def test_file_list_project_uses_the_project_route() -> None:
    payload = {
        "items": [
            {
                "id": FILE_ID,
                "filename": "spec.md",
                "mime_type": "text/markdown",
                "size_bytes": 12,
                "current_revision": 1,
                "updated_at": "2026-12-01T10:00:00+00:00",
            }
        ],
        "total_count": 1,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    api = StubApi({"GET": [payload]})
    code, out = _run(
        file_cmd, "file", ["list", "--project", PROJECT_ID], api=api
    )
    assert code == 0
    assert api.calls[0]["path"] == f"/api/projects/{PROJECT_ID}/files"
    assert "spec.md" in out


def test_file_list_default_route_honours_include_archived() -> None:
    payload = {
        "items": [],
        "total_count": 0,
        "offset": 0,
        "limit": 25,
        "has_more": False,
    }
    api = StubApi({"GET": [payload]})
    code, _ = _run(
        file_cmd, "file", ["list", "--include-archived"], api=api
    )
    assert code == 0
    assert api.calls[0]["path"] == "/api/files"
    assert api.calls[0]["params"] == {
        "limit": 25,
        "offset": 0,
        "include_archived": "true",
    }


def test_unknown_action_is_a_usage_error() -> None:
    api = StubApi({})
    with pytest.raises(CliError) as excinfo:
        request_cmd.run(
            argparse.Namespace(request_command="bogus"),
            _config(),
            client=api,
            stdin=io.StringIO(""),
            stdout=io.StringIO(),
        )
    assert excinfo.value.code == "usage"
