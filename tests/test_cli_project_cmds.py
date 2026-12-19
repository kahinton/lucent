"""Tests for the ``lucent-cli project`` command group.

The HTTP layer is mocked throughout with a recording stub, so every assertion
about a request is made against the actual method, path, query parameters, and
JSON body the command produced. No network and no database.

Coverage follows the task: discovery and registry wiring, list/get rendering,
the pagination envelope, create/update confirmation gating, the non-TTY refusal
(including the refusal to drain a piped ``--instructions -``), the ``--json``
envelope shape, 403 classification (allowlist versus role), not-found handling,
and the hard boundary that ``DELETE /api/projects/{id}`` is never called.
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

import pytest

from lucent.cli import commands as command_modules
from lucent.cli.client import ApiError, ApiScopeError
from lucent.cli.commands import project as project_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import _PARSER_FACTORIES, COMMANDS, build_parser

PROJECT_ID = "3f2a1b2c-0000-4000-8000-000000000001"
OTHER_ID = "9e8d7c6b-0000-4000-8000-000000000002"
SECRET = "hs_super_secret_key_value"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command")
    project_cmd.add_parser(subparsers)
    return parser


def _parse(*argv: str) -> argparse.Namespace:
    return _parser().parse_args(["project", *argv])


def _config(json_output: bool = False) -> CliConfig:
    return CliConfig(
        host="http://test",
        api_key=SECRET,
        output="json" if json_output else "human",
    )


def _run(
    args: argparse.Namespace,
    stub: "StubApi",
    *,
    json_output: bool = False,
    stdin: io.StringIO | None = None,
    stdout: io.StringIO | None = None,
    confirm: Any = None,
) -> tuple[int, io.StringIO]:
    out = io.StringIO() if stdout is None else stdout
    code = project_cmd.run(
        args,
        _config(json_output),
        client=stub,
        stdin=stdin if stdin is not None else FakeTTY(""),
        stdout=out,
        confirm=confirm,
    )
    return code, out


class StubApi:
    """A recording stand-in for :class:`ApiClient`.

    ``responses`` maps an HTTP method to a queue of payloads or exceptions;
    each call pops one. An unqueued call fails loudly, so a test that should
    make no request does not need a separate assertion to prove it.
    """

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
        result = queue.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def get(self, path: str, *, params: Any = None) -> Any:
        return self._call("GET", path, {"params": params})

    def post(self, path: str, *, json: Any = None, data: Any = None) -> Any:
        return self._call("POST", path, {"json": json})

    def patch(self, path: str, *, json: Any = None) -> Any:
        return self._call("PATCH", path, {"json": json})

    def delete(self, path: str) -> Any:
        return self._call("DELETE", path, {})

    def close(self) -> None:  # pragma: no cover - run() does not own this client
        pass


class FakeTTY(io.StringIO):
    """An in-memory stdin that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


def _project(
    *,
    project_id: str = PROJECT_ID,
    name: str = "Alpha Project",
    instructions: str | None = "Be terse and cite files.",
    session_count: int = 3,
    file_count: int = 2,
    **extra: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": project_id,
        "name": name,
        "instructions": instructions,
        "session_count": session_count,
        "file_count": file_count,
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T11:30:00+00:00",
        "organization_id": "22222222-0000-4000-8000-000000000002",
        "user_id": "11111111-0000-4000-8000-000000000001",
    }
    base.update(extra)
    return base


def _page(
    items: list[dict[str, Any]],
    *,
    total: int | None = None,
    offset: int = 0,
    limit: int = 25,
    has_more: bool | None = None,
) -> dict[str, Any]:
    resolved_total = len(items) if total is None else total
    return {
        "items": items,
        "total_count": resolved_total,
        "offset": offset,
        "limit": limit,
        "has_more": (
            offset + len(items) < resolved_total if has_more is None else has_more
        ),
    }


# ---------------------------------------------------------------------------
# Discovery and parsing
# ---------------------------------------------------------------------------


def test_group_is_discovered_and_wired() -> None:
    found = {item.name: item for item in command_modules.discover_commands()}
    assert found["project"].conforms
    assert COMMANDS["project"] is project_cmd.run
    assert _PARSER_FACTORIES["project"] is project_cmd.add_parser


def test_main_parser_accepts_the_group() -> None:
    args = build_parser().parse_args(["project", "list", "--limit", "5"])
    assert args.command == "project"
    assert args.project_command == "list"
    assert args.limit == 5


@pytest.mark.parametrize(
    "argv",
    [
        ("list",),
        ("get", PROJECT_ID),
        ("create", "Alpha"),
        ("update", PROJECT_ID),
        ("files", PROJECT_ID),
        ("memories", PROJECT_ID),
        ("sessions", PROJECT_ID),
    ],
)
def test_every_action_parses(argv: tuple[str, ...]) -> None:
    args = _parse(*argv)
    assert args.project_command == argv[0]


def test_get_rejects_a_malformed_id_at_parse_time() -> None:
    with pytest.raises(SystemExit):
        _parse("get", "not-a-uuid")


# ---------------------------------------------------------------------------
# list / get rendering
# ---------------------------------------------------------------------------


def test_list_renders_short_id_name_and_counts() -> None:
    stub = StubApi({"GET": [_page([_project()])]})

    code, out = _run(_parse("list"), stub)

    assert code == 0
    assert stub.calls == [
        {"method": "GET", "path": "/api/projects", "params": {"limit": 25, "offset": 0}}
    ]
    lines = out.getvalue().splitlines()
    row = next(line for line in lines if "Alpha Project" in line)
    assert row.startswith("3f2a1b2c")
    assert row.split()[-2:] == ["3", "2"]
    assert "1 of 1 shown" in out.getvalue()


def test_list_json_envelope_and_no_local_truncation(capsys: pytest.CaptureFixture[str]) -> None:
    long_name = "N" * 300
    stub = StubApi({"GET": [_page([_project(name=long_name)], total=2, has_more=True)]})

    code, _ = _run(_parse("list"), stub, json_output=True)

    assert code == 0
    emitted = capsys.readouterr().out
    payload = json.loads(emitted)
    assert payload["command"] == "project"
    assert payload["ok"] is True
    data = payload["data"]
    assert data["action"] == "list"
    assert data["items"][0]["name"] == long_name
    assert data["total_count"] == 2
    assert data["offset"] == 0
    assert data["limit"] == 25
    assert data["has_more"] is True
    assert SECRET not in emitted


def test_list_empty_is_a_clean_message() -> None:
    stub = StubApi({"GET": [_page([])]})
    code, out = _run(_parse("list"), stub)
    assert code == 0
    assert out.getvalue() == "No projects found.\n"


def test_get_renders_name_instructions_counts_and_timestamps() -> None:
    project = _project(instructions="Line one\nLine two")
    stub = StubApi({"GET": [project]})

    code, out = _run(_parse("get", PROJECT_ID), stub)

    assert code == 0
    assert stub.calls[0]["path"] == f"/api/projects/{PROJECT_ID}"
    text = out.getvalue()
    assert "Alpha Project" in text
    assert "Sessions:    3" in text
    assert "Files:       2" in text
    assert "2026-12-01T10:00:00+00:00" in text
    assert "2026-12-02T11:30:00+00:00" in text
    assert "  Line one" in text
    assert "  Line two" in text


def test_get_json_returns_the_whole_project(capsys: pytest.CaptureFixture[str]) -> None:
    stub = StubApi({"GET": [_project()]})

    code, _ = _run(_parse("get", PROJECT_ID), stub, json_output=True)

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["action"] == "get"
    assert payload["data"]["project"]["id"] == PROJECT_ID
    assert payload["data"]["project"]["instructions"] == "Be terse and cite files."


def test_get_unknown_id_is_a_clear_not_found_error() -> None:
    not_found = ApiError(
        "Not found (HTTP 404): Project not found.",
        status_code=404,
        payload={"detail": "Project not found"},
    )
    stub = StubApi({"GET": [not_found]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("get", OTHER_ID), stub)

    error = excinfo.value
    assert error.code == "not_found"
    assert OTHER_ID in str(error)
    assert "project list" in str(error)
    assert "Traceback" not in str(error)


# ---------------------------------------------------------------------------
# create: confirmation gating
# ---------------------------------------------------------------------------


def test_create_prompt_states_the_change_then_posts() -> None:
    created = _project(name="Alpha")
    stub = StubApi({"POST": [created]})

    code, out = _run(
        _parse("create", "Alpha", "--instructions", "Be terse"), stub, stdin=FakeTTY("y\n")
    )

    assert code == 0
    prompt = out.getvalue()
    assert "Create project 'Alpha'" in prompt
    assert "instructions (8 characters)" in prompt
    assert "? [y/N]" in prompt
    assert stub.calls == [
        {
            "method": "POST",
            "path": "/api/projects",
            "json": {"name": "Alpha", "instructions": "Be terse"},
        }
    ]
    assert f"Created project {PROJECT_ID}" in prompt


def test_create_declined_makes_no_request() -> None:
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(_parse("create", "Alpha"), stub, stdin=FakeTTY("n\n"))

    assert excinfo.value.code == "cancelled"
    assert stub.calls == []


def test_create_yes_skips_the_prompt_and_posts() -> None:
    stub = StubApi({"POST": [_project(name="Alpha")]})

    code, out = _run(
        _parse("create", "Alpha", "--yes"), stub, stdin=io.StringIO("")
    )

    assert code == 0
    assert "? [y/N]" not in out.getvalue()
    assert stub.calls[0]["json"] == {"name": "Alpha"}


def test_create_non_tty_refuses_without_yes() -> None:
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(_parse("create", "Alpha"), stub, stdin=io.StringIO(""))

    assert excinfo.value.code == "confirmation_required"
    assert "--yes" in str(excinfo.value)
    assert stub.calls == []


def test_create_stdin_instructions_refuses_before_draining_the_pipe() -> None:
    stream = io.StringIO("piped instructions\n")
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(_parse("create", "Alpha", "--instructions", "-"), stub, stdin=stream)

    assert excinfo.value.code == "confirmation_required"
    assert stub.calls == []
    assert stream.tell() == 0, "stdin must not be consumed before the gate refuses"


def test_create_stdin_instructions_with_yes_reads_stdin() -> None:
    stub = StubApi({"POST": [_project(name="Alpha")]})
    stream = io.StringIO("piped instructions\n")

    code, _ = _run(
        _parse("create", "Alpha", "--instructions", "-", "--yes"), stub, stdin=stream
    )

    assert code == 0
    assert stub.calls[0]["json"] == {"name": "Alpha", "instructions": "piped instructions"}


def test_create_instructions_from_a_file(tmp_path: Path) -> None:
    instructions = tmp_path / "instructions.txt"
    instructions.write_text("From a file\n", encoding="utf-8")
    stub = StubApi({"POST": [_project(name="Alpha")]})

    code, _ = _run(
        _parse("create", "Alpha", "--instructions", f"@{instructions}", "--yes"), stub
    )

    assert code == 0
    assert stub.calls[0]["json"] == {"name": "Alpha", "instructions": "From a file"}


def test_create_missing_instruction_file_is_a_read_error() -> None:
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(_parse("create", "Alpha", "--instructions", "@/no/such/file", "--yes"), stub)

    assert excinfo.value.code == "read_error"
    assert stub.calls == []


# ---------------------------------------------------------------------------
# update: confirmation gating
# ---------------------------------------------------------------------------


def test_update_requires_at_least_one_change() -> None:
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(_parse("update", PROJECT_ID), stub)

    assert excinfo.value.code == "usage"
    assert stub.calls == []


def test_update_non_tty_refuses_without_yes() -> None:
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(
            _parse("update", PROJECT_ID, "--name", "Renamed"),
            stub,
            stdin=io.StringIO(""),
        )

    assert excinfo.value.code == "confirmation_required"
    assert stub.calls == []


def test_update_stdin_instructions_refuses_before_draining_the_pipe() -> None:
    stream = io.StringIO("piped instructions\n")
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(
            _parse("update", PROJECT_ID, "--instructions", "-"),
            stub,
            stdin=stream,
        )

    assert excinfo.value.code == "confirmation_required"
    assert stub.calls == []
    assert stream.tell() == 0


def test_update_prompt_states_the_change_then_patches() -> None:
    stub = StubApi({"PATCH": [_project(name="Renamed")]})

    code, out = _run(
        _parse("update", PROJECT_ID, "--name", "Renamed", "--instructions", "New text"),
        stub,
        stdin=FakeTTY("y\n"),
    )

    assert code == 0
    prompt = out.getvalue()
    assert "set name to 'Renamed'" in prompt
    assert "replace instructions (8 characters)" in prompt
    assert stub.calls == [
        {
            "method": "PATCH",
            "path": f"/api/projects/{PROJECT_ID}",
            "json": {"name": "Renamed", "instructions": "New text"},
        }
    ]


def test_update_declined_makes_no_request() -> None:
    stub = StubApi()

    with pytest.raises(CliError) as excinfo:
        _run(
            _parse("update", PROJECT_ID, "--name", "Renamed"),
            stub,
            stdin=FakeTTY("n\n"),
        )

    assert excinfo.value.code == "cancelled"
    assert stub.calls == []


def test_update_sends_only_the_fields_provided() -> None:
    stub = StubApi({"PATCH": [_project(name="Renamed")]})

    code, _ = _run(
        _parse("update", PROJECT_ID, "--name", "Renamed", "--yes"), stub
    )

    assert code == 0
    assert stub.calls[0]["json"] == {"name": "Renamed"}


def test_update_unknown_id_is_not_found() -> None:
    not_found = ApiError(
        "Not found (HTTP 404): Project not found.",
        status_code=404,
        payload={"detail": "Project not found"},
    )
    stub = StubApi({"PATCH": [not_found]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("update", OTHER_ID, "--name", "Renamed", "--yes"), stub)

    assert excinfo.value.code == "not_found"
    assert OTHER_ID in str(excinfo.value)


# ---------------------------------------------------------------------------
# 403 classification
# ---------------------------------------------------------------------------


def test_403_allowlist_denial_is_reported_as_a_scope_gap() -> None:
    scope = ApiScopeError(
        "Permission denied (HTTP 403): API key scope 'cli' does not allow this endpoint.",
        status_code=403,
        payload={"detail": "API key scope 'cli' does not allow this endpoint"},
    )
    stub = StubApi({"GET": [scope]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("list"), stub)

    error = excinfo.value
    assert error.code == "scope_gap"
    assert "CLI_ALLOWED_ROUTES" in str(error)
    assert "DELETE /api/projects/{id}" in str(error)


def test_403_owner_only_denial_is_not_mislabeled_as_a_scope_gap() -> None:
    role = ApiScopeError(
        "Permission denied (HTTP 403): Only the organization owner can do this.",
        status_code=403,
        payload={"detail": "Only the organization owner can do this."},
    )
    stub = StubApi({"POST": [role]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("create", "Alpha", "--yes"), stub, stdin=io.StringIO(""))

    error = excinfo.value
    assert error.code == "forbidden"
    assert "role problem" in str(error)
    assert "organization owner" in str(error)
    assert "CLI_ALLOWED_ROUTES" not in str(error)


# ---------------------------------------------------------------------------
# files / memories / sessions
# ---------------------------------------------------------------------------


def test_files_renders_every_column_and_paging_params() -> None:
    file_row = {
        "id": "aaaaaaaa-0000-4000-8000-000000000001",
        "filename": "report.pdf",
        "display_name": "Q4 Report",
        "mime_type": "application/pdf",
        "size_bytes": 1280,
    }
    stub = StubApi({"GET": [_page([file_row], total=20, offset=10, limit=5)]})

    code, out = _run(_parse("files", PROJECT_ID, "--limit", "5", "--offset", "10"), stub)

    assert code == 0
    assert stub.calls[0]["path"] == f"/api/projects/{PROJECT_ID}/files"
    assert stub.calls[0]["params"] == {"limit": 5, "offset": 10}
    text = out.getvalue()
    assert "aaaaaaaa" in text
    assert "report.pdf" in text
    assert "Q4 Report" in text
    assert "application/pdf" in text
    assert "1.2 KB" in text
    assert "--offset 15" in text


def test_files_json_keeps_the_pagination_envelope(capsys: pytest.CaptureFixture[str]) -> None:
    file_row = {
        "id": "aaaaaaaa-0000-4000-8000-000000000001",
        "filename": "report.pdf",
        "display_name": "Q4 Report",
        "mime_type": "application/pdf",
        "size_bytes": 1280,
    }
    stub = StubApi({"GET": [_page([file_row], total=4, offset=1, limit=2, has_more=True)]})

    code, _ = _run(
        _parse("files", PROJECT_ID, "--limit", "2", "--offset", "1"),
        stub,
        json_output=True,
    )

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "files"
    assert data["project_id"] == PROJECT_ID
    assert data["items"][0]["filename"] == "report.pdf"
    assert data["total_count"] == 4
    assert data["offset"] == 1
    assert data["limit"] == 2
    assert data["has_more"] is True


def test_memories_renders_preview_and_sends_limit(capsys) -> None:
    content = "A very long memory body " * 20
    memory = {
        "id": "bbbbbbbb-0000-4000-8000-000000000001",
        "type": "technical",
        "importance": 7,
        "content": content,
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T11:30:00+00:00",
    }
    stub = StubApi({"GET": [_page([memory], total=9, limit=3)]})

    code, out = _run(_parse("memories", PROJECT_ID, "--limit", "3"), stub)

    assert code == 0
    assert stub.calls[0]["path"] == f"/api/projects/{PROJECT_ID}/memories"
    assert stub.calls[0]["params"] == {"limit": 3, "offset": 0}
    text = out.getvalue()
    assert "bbbbbbbb" in text
    assert "technical" in text
    assert "7" in text
    assert "…" in text
    assert content not in text

    # JSON must not truncate the payload the server returned.
    capsys.readouterr()
    stub_json = StubApi({"GET": [_page([memory], total=9, limit=3)]})
    _run(_parse("memories", PROJECT_ID, "--limit", "3"), stub_json, json_output=True)
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["items"][0]["content"] == content


def test_sessions_renders_short_id_timestamps_and_message_count() -> None:
    session = {
        "id": "cccccccc-0000-4000-8000-000000000001",
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T11:30:00+00:00",
        "message_count": 7,
    }
    stub = StubApi({"GET": [_page([session])]})

    code, out = _run(_parse("sessions", PROJECT_ID), stub)

    assert code == 0
    assert stub.calls[0]["path"] == f"/api/projects/{PROJECT_ID}/sessions"
    text = out.getvalue()
    assert "cccccccc" in text
    assert "2026-12-01 10:00:00" in text
    assert "2026-12-02 11:30:00" in text
    row = next(line for line in text.splitlines() if line.startswith("cccccccc"))
    assert row.split()[-1] == "7"


def test_subresource_unknown_project_is_not_found() -> None:
    not_found = ApiError(
        "Not found (HTTP 404): Project not found.",
        status_code=404,
        payload={"detail": "Project not found"},
    )
    stub = StubApi({"GET": [not_found]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("files", OTHER_ID), stub)

    assert excinfo.value.code == "not_found"
    assert OTHER_ID in str(excinfo.value)


# ---------------------------------------------------------------------------
# Hard boundary: the project itself is never deleted
# ---------------------------------------------------------------------------


def test_delete_project_is_never_called() -> None:
    project = _project()
    stub = StubApi(
        {
            "GET": [
                _page([project, _project(project_id=OTHER_ID, name="Beta")]),
                project,
                _page([]),
                _page([]),
                _page([]),
            ],
            "POST": [project],
            "PATCH": [project],
        }
    )

    _run(_parse("list"), stub)
    _run(_parse("get", PROJECT_ID), stub)
    _run(_parse("create", "Alpha", "--yes"), stub, stdin=io.StringIO(""))
    _run(_parse("update", PROJECT_ID, "--name", "Renamed", "--yes"), stub)
    _run(_parse("files", PROJECT_ID), stub)
    _run(_parse("memories", PROJECT_ID), stub)
    _run(_parse("sessions", PROJECT_ID), stub)

    assert {call["method"] for call in stub.calls} == {"GET", "POST", "PATCH"}
    assert all(call["method"] != "DELETE" for call in stub.calls)
    assert not any(
        call["method"] == "DELETE" and call["path"] == f"/api/projects/{PROJECT_ID}"
        for call in stub.calls
    )


def test_help_states_that_deletion_is_unavailable() -> None:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command")
    group = project_cmd.add_parser(subparsers)
    description = group.description
    assert "Deleting a project is not available" in description
    assert "DELETE /api/projects/{id}" in description
    assert "project" in parser.format_help()
