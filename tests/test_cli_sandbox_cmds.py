"""Tests for the ``lucent-cli sandbox`` command group.

The HTTP layer is mocked throughout with a recording stub, so every assertion
about a request is made against the actual path the command produced. No
network and no database. The stub exposes only ``get`` on purpose: a read-only
command group that reached for a mutation would fail loudly here.

Coverage follows the task: discovery and registry wiring, list/get rendering,
approved-only filtering, env-var redaction (human and ``--json``), 403
classification (allowlist gap versus role denial), the ``--json`` envelope
shape, and the hard boundary that no sandbox mutation is ever called.
"""

from __future__ import annotations

import argparse
import io
import json
from typing import Any

import pytest

from lucent.cli import commands as command_modules
from lucent.cli.client import ApiScopeError
from lucent.cli.commands import sandbox as sandbox_cmd
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError
from lucent.cli.main import _PARSER_FACTORIES, COMMANDS, build_parser

TEMPLATE_ID = "3f2a1b2c-0000-4000-8000-000000000001"
OTHER_ID = "9e8d7c6b-0000-4000-8000-000000000002"
SECRET_VALUE = "sk_live_do_not_print_me"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command")
    sandbox_cmd.add_parser(subparsers)
    return parser


def _parse(*argv: str) -> argparse.Namespace:
    return _parser().parse_args(["sandbox", *argv])


def _config(json_output: bool = False) -> CliConfig:
    return CliConfig(
        host="http://test",
        api_key="hs_test_key_value",
        output="json" if json_output else "human",
    )


def _run(
    args: argparse.Namespace,
    stub: "StubApi",
    *,
    json_output: bool = False,
) -> tuple[int, io.StringIO]:
    out = io.StringIO()
    code = sandbox_cmd.run(
        args,
        _config(json_output),
        client=stub,
        stdout=out,
    )
    return code, out


class StubApi:
    """A recording, read-only stand-in for :class:`ApiClient`.

    Only ``get`` exists. An unqueued call fails loudly, so a test that should
    make no request does not need a separate assertion to prove it, and a
    command that tried to mutate would raise ``AttributeError``.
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

    def close(self) -> None:  # pragma: no cover - run() does not own this client
        pass


def _template(
    *,
    template_id: str = TEMPLATE_ID,
    name: str = "python-web",
    status: str = "approved",
    image: str = "python:3.12-slim",
    network_mode: str = "none",
    memory_limit: str = "2g",
    cpu_limit: float = 2.0,
    disk_limit: str = "10g",
    timeout_seconds: int = 1800,
    env_vars: dict[str, Any] | None = None,
    setup_commands: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": template_id,
        "name": name,
        "status": status,
        "description": "Python web work",
        "scope": "instance",
        "image": image,
        "repo_url": None,
        "branch": "main",
        "working_dir": "/workspace",
        "network_mode": network_mode,
        "allowed_hosts": [],
        "memory_limit": memory_limit,
        "cpu_limit": cpu_limit,
        "disk_limit": disk_limit,
        "timeout_seconds": timeout_seconds,
        "setup_commands": setup_commands or [],
        "env_vars": env_vars or {},
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T11:30:00+00:00",
        "created_by": "11111111-0000-4000-8000-000000000001",
        "owner_user_id": "11111111-0000-4000-8000-000000000001",
        "owner_group_id": None,
        "organization_id": "22222222-0000-4000-8000-000000000002",
    }
    base.update(extra)
    return base


def _page(
    items: list[dict[str, Any]],
    *,
    total: int | None = None,
    offset: int = 0,
    limit: int = 100,
    has_more: bool = False,
    sandboxes_enabled: bool = True,
) -> dict[str, Any]:
    resolved_total = len(items) if total is None else total
    return {
        "items": items,
        "total_count": resolved_total,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "sandboxes_enabled": sandboxes_enabled,
        "custom_tooling_enabled": True,
    }


def _scope_error(detail: str) -> ApiScopeError:
    return ApiScopeError(
        "Permission denied (HTTP 403)",
        status_code=403,
        payload={"detail": detail},
    )


# ---------------------------------------------------------------------------
# Discovery and parsing
# ---------------------------------------------------------------------------


def test_group_is_discovered_and_wired() -> None:
    found = {item.name: item for item in command_modules.discover_commands()}
    assert found["sandbox"].conforms
    assert COMMANDS["sandbox"] is sandbox_cmd.run
    assert _PARSER_FACTORIES["sandbox"] is sandbox_cmd.add_parser


def test_main_parser_accepts_the_group() -> None:
    args = build_parser().parse_args(["sandbox", "list", "--all"])
    assert args.command == "sandbox"
    assert args.sandbox_command == "list"
    assert args.all is True


@pytest.mark.parametrize(
    "argv",
    [
        ("list",),
        ("get", TEMPLATE_ID),
        ("get", "python-web"),
    ],
)
def test_every_action_parses(argv: tuple[str, ...]) -> None:
    args = _parse(*argv)
    assert args.sandbox_command == argv[0]


def test_missing_action_is_a_usage_error() -> None:
    with pytest.raises(SystemExit):
        _parse()


def test_unknown_action_is_reported_by_run() -> None:
    stub = StubApi()
    args = argparse.Namespace(sandbox_command="launch")
    with pytest.raises(CliError) as excinfo:
        sandbox_cmd.run(args, _config(), client=stub, stdout=io.StringIO())
    assert excinfo.value.exit_code == 2
    assert excinfo.value.code == "usage"


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def test_list_requests_templates_and_renders_the_columns() -> None:
    stub = StubApi({"GET": [_page([_template()])]})

    code, out = _run(_parse("list"), stub)

    assert code == 0
    assert stub.calls == [
        {"method": "GET", "path": "/api/sandboxes/templates", "params": None}
    ]
    text = out.getvalue()
    lines = text.splitlines()
    header = next(line for line in lines if line.lstrip().startswith("NAME"))
    assert [*header.split()] == [
        "NAME",
        "ID",
        "STATUS",
        "IMAGE",
        "NETWORK",
        "MEM",
        "CPU",
        "DISK",
        "TIMEOUT",
    ]
    row = next(line for line in lines if "python-web" in line)
    assert "3f2a1b2c" in row
    assert "approved" in row
    assert "python:3.12-slim" in row
    assert "none" in row
    assert "2g" in row
    assert "2" in row
    assert "10g" in row
    assert "1800s" in row
    assert "1 of 1 approved templates shown" in text
    assert "--all" in text


def test_list_defaults_to_approved_only() -> None:
    stub = StubApi(
        {
            "GET": [
                _page(
                    [
                        _template(name="ready"),
                        _template(
                            template_id=OTHER_ID, name="waiting", status="proposed"
                        ),
                        _template(
                            template_id="44444444-0000-4000-8000-000000000004",
                            name="dropped",
                            status="rejected",
                        ),
                    ],
                    total=3,
                )
            ]
        }
    )

    code, out = _run(_parse("list"), stub)

    assert code == 0
    text = out.getvalue()
    assert "ready" in text
    assert "waiting" not in text
    assert "dropped" not in text
    assert "1 of 3 approved templates shown" in text


def test_list_all_includes_every_status() -> None:
    stub = StubApi(
        {
            "GET": [
                _page(
                    [
                        _template(name="ready"),
                        _template(
                            template_id=OTHER_ID, name="waiting", status="proposed"
                        ),
                    ],
                    total=2,
                )
            ]
        }
    )

    code, out = _run(_parse("list", "--all"), stub)

    assert code == 0
    text = out.getvalue()
    assert "ready" in text
    assert "waiting" in text
    assert "2 of 2 templates shown" in text


def test_list_empty_is_a_clean_message() -> None:
    stub = StubApi({"GET": [_page([])]})

    code, out = _run(_parse("list"), stub)

    assert code == 0
    assert "No sandbox templates matched." in out.getvalue()
    assert "0 of 0" in out.getvalue()


def test_list_reports_disabled_sandboxes() -> None:
    stub = StubApi({"GET": [_page([], sandboxes_enabled=False)]})

    code, out = _run(_parse("list"), stub)

    assert code == 0
    assert "Sandboxes are disabled for this organization." in out.getvalue()


def test_list_reports_a_server_page_boundary() -> None:
    stub = StubApi({"GET": [_page([_template()], total=150, has_more=True)]})

    code, out = _run(_parse("list"), stub)

    assert code == 0
    assert "More templates exist" in out.getvalue()


def test_list_json_envelope_shape(capsys: pytest.CaptureFixture[str]) -> None:
    stub = StubApi(
        {
            "GET": [
                _page(
                    [_template(env_vars={"API_TOKEN": SECRET_VALUE})],
                    total=1,
                )
            ]
        }
    )

    code, _ = _run(_parse("list"), stub, json_output=True)

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "sandbox"
    assert payload["ok"] is True
    data = payload["data"]
    assert data["action"] == "list"
    assert data["total_count"] == 1
    assert data["offset"] == 0
    assert data["limit"] == 100
    assert data["has_more"] is False
    assert data["shown"] == 1
    assert data["approved_only"] is True
    assert data["sandboxes_enabled"] is True
    assert data["items"][0]["name"] == "python-web"
    # The env-var value never appears anywhere in the JSON document.
    assert SECRET_VALUE not in json.dumps(payload)


def test_list_json_approved_only_false_with_all(
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub = StubApi(
        {
            "GET": [
                _page(
                    [
                        _template(name="ready"),
                        _template(
                            template_id=OTHER_ID, name="waiting", status="proposed"
                        ),
                    ],
                    total=2,
                )
            ]
        }
    )

    code, _ = _run(_parse("list", "--all"), stub, json_output=True)

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["approved_only"] is False
    assert data["shown"] == 2
    assert [item["name"] for item in data["items"]] == ["ready", "waiting"]


def test_list_json_defaults_to_the_approved_selection(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """JSON shows the same selection as the human view, not every record.

    A proposed template cannot be launched, so a script listing what it may
    run must not receive it; ``total_count`` still reports the server's total.
    """
    stub = StubApi(
        {
            "GET": [
                _page(
                    [
                        _template(name="ready"),
                        _template(
                            template_id=OTHER_ID, name="waiting", status="proposed"
                        ),
                    ],
                    total=2,
                )
            ]
        }
    )

    code, _ = _run(_parse("list"), stub, json_output=True)

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [item["name"] for item in data["items"]] == ["ready"]
    assert data["shown"] == 1
    assert data["total_count"] == 2
    assert data["approved_only"] is True


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def test_get_by_uuid_fetches_the_template_directly() -> None:
    stub = StubApi({"GET": [_template()]})

    code, out = _run(_parse("get", TEMPLATE_ID), stub)

    assert code == 0
    assert stub.calls == [
        {"method": "GET", "path": f"/api/sandboxes/templates/{TEMPLATE_ID}", "params": None}
    ]
    text = out.getvalue()
    assert f"id:            {TEMPLATE_ID}" in text
    assert "name:          python-web" in text
    assert "status:        approved" in text
    assert "image:         python:3.12-slim" in text
    assert "network:       none" in text
    assert "limits:        memory 2g, cpu 2, disk 10g" in text
    assert "timeout:       1800s" in text


def test_get_by_name_lists_then_fetches_the_detail() -> None:
    stub = StubApi({"GET": [_page([_template()]), _template()]})

    code, out = _run(_parse("get", "python-web"), stub)

    assert code == 0
    assert [call["path"] for call in stub.calls] == [
        "/api/sandboxes/templates",
        f"/api/sandboxes/templates/{TEMPLATE_ID}",
    ]
    assert "python-web" in out.getvalue()


def test_get_by_name_is_case_insensitive() -> None:
    stub = StubApi({"GET": [_page([_template()]), _template()]})

    code, _ = _run(_parse("get", "PYTHON-WEB"), stub)

    assert code == 0
    assert len(stub.calls) == 2


def test_get_renders_setup_commands_and_ownership() -> None:
    stub = StubApi(
        {
            "GET": [
                _template(
                    setup_commands=["pip install -e .", "pytest -q"],
                    allowed_hosts=["pypi.org", "github.com"],
                    repo_url="https://example.test/repo.git",
                )
            ]
        }
    )

    code, out = _run(_parse("get", TEMPLATE_ID), stub)

    assert code == 0
    text = out.getvalue()
    assert "repo:          https://example.test/repo.git @ main" in text
    assert "allowed hosts: pypi.org, github.com" in text
    assert "setup commands (2):" in text
    assert "  1. pip install -e ." in text
    assert "  2. pytest -q" in text
    assert "created:" in text
    assert "owner:" in text


def test_get_unknown_name_lists_available_names() -> None:
    stub = StubApi({"GET": [_page([_template()])]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("get", "missing"), stub)

    error = excinfo.value
    assert error.code == "not_found"
    assert "missing" in str(error)
    assert "python-web" in str(error)
    # The name miss must not fall through to a by-id request.
    assert len(stub.calls) == 1


def test_get_404_is_a_not_found_error() -> None:
    from lucent.cli.client import ApiError

    stub = StubApi(
        {"GET": [ApiError("Not found (HTTP 404)", status_code=404, payload={})]}
    )

    with pytest.raises(CliError) as excinfo:
        _run(_parse("get", TEMPLATE_ID), stub)

    assert excinfo.value.code == "not_found"


def test_get_empty_identifier_is_a_usage_error() -> None:
    stub = StubApi()
    args = argparse.Namespace(sandbox_command="get", template="  ")

    with pytest.raises(CliError) as excinfo:
        sandbox_cmd.run(args, _config(), client=stub, stdout=io.StringIO())

    assert excinfo.value.exit_code == 2
    assert excinfo.value.code == "usage"


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


def test_env_var_markers_never_carry_values() -> None:
    marked = sandbox_cmd._env_vars_marker(
        {"TOKEN": SECRET_VALUE, "EMPTY": "", "BLANK": "   ", "NONE": None, "FLAG": 1}
    )
    assert marked == {
        "BLANK": "unset",
        "EMPTY": "unset",
        "FLAG": "set",
        "NONE": "unset",
        "TOKEN": "set",
    }
    assert SECRET_VALUE not in json.dumps(marked)


def test_env_var_markers_tolerate_a_non_mapping() -> None:
    assert sandbox_cmd._env_vars_marker(None) == {}
    assert sandbox_cmd._env_vars_marker(["A=1"]) == {}


def test_redact_template_does_not_mutate_the_input() -> None:
    source = _template(env_vars={"TOKEN": SECRET_VALUE})

    redacted = sandbox_cmd._redact_template(source)

    assert source["env_vars"] == {"TOKEN": SECRET_VALUE}
    assert redacted["env_vars"] == {"TOKEN": "set"}
    assert redacted["name"] == source["name"]


def test_get_human_output_shows_names_and_markers_only() -> None:
    stub = StubApi(
        {"GET": [_template(env_vars={"API_TOKEN": SECRET_VALUE, "SPARE": ""})]}
    )

    code, out = _run(_parse("get", TEMPLATE_ID), stub)

    assert code == 0
    text = out.getvalue()
    assert "env vars (values are never shown):" in text
    assert "  API_TOKEN: set" in text
    assert "  SPARE: unset" in text
    assert SECRET_VALUE not in text


def test_get_json_redacts_env_var_values(capsys: pytest.CaptureFixture[str]) -> None:
    stub = StubApi({"GET": [_template(env_vars={"API_TOKEN": SECRET_VALUE})]})

    code, _ = _run(_parse("get", TEMPLATE_ID), stub, json_output=True)

    assert code == 0
    document = capsys.readouterr().out
    assert SECRET_VALUE not in document
    payload = json.loads(document)
    assert payload["command"] == "sandbox"
    assert payload["ok"] is True
    assert payload["data"]["action"] == "get"
    assert payload["data"]["template"]["env_vars"] == {"API_TOKEN": "set"}
    assert payload["data"]["template"]["image"] == "python:3.12-slim"


def test_get_with_no_env_vars_says_none() -> None:
    stub = StubApi({"GET": [_template()]})

    code, out = _run(_parse("get", TEMPLATE_ID), stub)

    assert code == 0
    assert "env vars:      (none)" in out.getvalue()


# ---------------------------------------------------------------------------
# 403 classification
# ---------------------------------------------------------------------------


def test_403_allowlist_denial_is_reported_as_a_scope_gap() -> None:
    stub = StubApi(
        {
            "GET": [
                _scope_error("API key scope 'cli' does not allow this endpoint")
            ]
        }
    )

    with pytest.raises(CliError) as excinfo:
        _run(_parse("list"), stub)

    error = excinfo.value
    assert error.code == "scope_gap"
    assert error.exit_code == 1
    assert "CLI_ALLOWED_ROUTES" in str(error)
    assert "restart" in str(error)
    assert "role problem" not in str(error)


def test_403_role_denial_is_not_mislabeled_as_a_scope_gap() -> None:
    stub = StubApi(
        {
            "GET": [
                _scope_error("Only administrators can configure Docker bind mounts")
            ]
        }
    )

    with pytest.raises(CliError) as excinfo:
        _run(_parse("list"), stub)

    error = excinfo.value
    assert error.code == "forbidden"
    assert "role problem" in str(error)
    assert "CLI_ALLOWED_ROUTES" not in str(error)


def test_bad_response_shape_is_reported() -> None:
    stub = StubApi({"GET": [["not", "an", "object"]]})

    with pytest.raises(CliError) as excinfo:
        _run(_parse("list"), stub)

    assert excinfo.value.code == "bad_response"


# ---------------------------------------------------------------------------
# Read-only boundary
# ---------------------------------------------------------------------------


def test_no_action_can_mutate_the_server() -> None:
    """The stub has no post/patch/delete; every action only ever GETs."""
    stub = StubApi({"GET": [_page([_template()]), _template()]})

    _run(_parse("list"), stub)
    _run(_parse("get", TEMPLATE_ID), stub)

    assert [call["method"] for call in stub.calls] == ["GET", "GET"]
    assert not hasattr(stub, "post")
    assert not hasattr(stub, "patch")
    assert not hasattr(stub, "delete")


def test_module_never_references_mutation_paths() -> None:
    """``/api/sandboxes/{id}/exec`` and friends are absent from this module."""
    source = io.open(sandbox_cmd.__file__, encoding="utf-8").read()
    for forbidden in ("/exec", "/launch", "/stop", "/approve", "/reject", "/quota"):
        assert forbidden not in source
