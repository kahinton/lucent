"""Tests for the ``lucent-cli memory`` command group.

The HTTP layer is mocked throughout: command-level tests drive a recording
stub that captures the path, query parameters, and JSON body of each call, and
wire-format tests drive the real :class:`~lucent.cli.client.ApiClient` through
``httpx.MockTransport`` so repeated ``tags`` parameters and boolean encoding are
proven on the actual request URL rather than assumed.

Coverage follows the task's requirements: argument parsing for every action,
filter construction, truncation versus ``--full``, the ``--json`` envelope for
list and search, the delete confirmation gate, interactive versus piped create,
and the local enforcement of the server's 12,000/40,000 character limits.
"""

from __future__ import annotations

import argparse
import io
import json
from typing import Any

import httpx
import pytest

from lucent.cli.client import ApiClient
from lucent.cli.commands.memory import (
    _query_text,
    _search_params,
    add_parser,
    run,
)
from lucent.cli.config import CliConfig
from lucent.cli.errors import CliError

MEMORY_ID = "3f2a1b2c-0000-4000-8000-000000000001"
OTHER_ID = "9e8d7c6b-0000-4000-8000-000000000002"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lucent-cli")
    subparsers = parser.add_subparsers(dest="command")
    add_parser(subparsers)
    return parser


def _parse(*argv: str) -> argparse.Namespace:
    return _parser().parse_args(["memory", *argv])


def _config(json_output: bool = False) -> CliConfig:
    return CliConfig(
        host="http://test",
        api_key="hs_test",
        output="json" if json_output else "human",
    )


class StubApi:
    """A recording stand-in for :class:`ApiClient`.

    ``responses`` maps an HTTP method to a queue of payloads; each call pops
    one. An unqueued call fails loudly, so a test that should make no request
    does not need a separate assertion to prove it.
    """

    def __init__(self, responses: dict[str, list[Any]] | None = None) -> None:
        self.responses = {
            method: list(payloads)
            for method, payloads in (responses or {}).items()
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

    def close(self) -> None:  # pragma: no cover - run() does not own this client
        pass


class FakeTTY(io.StringIO):
    """An in-memory stdin that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


def _memory(
    *,
    memory_id: str = MEMORY_ID,
    memory_type: str = "technical",
    content: str = "A memory body",
    tags: list[str] | None = None,
    importance: int = 6,
    **extra: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": memory_id,
        "username": "kyle",
        "type": memory_type,
        "content": content,
        "content_truncated": False,
        "tags": ["lucent"] if tags is None else tags,
        "importance": importance,
        "related_memory_ids": [],
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-02T11:30:00+00:00",
        "similarity_score": None,
        "user_id": "11111111-0000-4000-8000-000000000001",
        "organization_id": "22222222-0000-4000-8000-000000000002",
        "last_accessed_at": None,
        "access_count": 0,
        "lifecycle_stage": "active",
    }
    base.update(extra)
    return base


def _search_payload(
    memories: list[dict[str, Any]],
    *,
    total: int | None = None,
    offset: int = 0,
    limit: int = 20,
    has_more: bool = False,
) -> dict[str, Any]:
    return {
        "memories": memories,
        "total_count": len(memories) if total is None else total,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
    }


def _run(
    argv: list[str],
    *,
    api: StubApi,
    config: CliConfig | None = None,
    stdin: io.StringIO | None = None,
    confirm: Any = None,
) -> tuple[int, str]:
    out = io.StringIO()
    code = run(
        _parse(*argv),
        config if config is not None else _config(),
        client=api,  # type: ignore[arg-type]
        stdin=stdin if stdin is not None else io.StringIO(""),
        stdout=out,
        confirm=confirm,
    )
    return code, out.getvalue()


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def test_list_parses_defaults() -> None:
    args = _parse("list")

    assert args.memory_command == "list"
    assert args.tags == []
    assert args.limit == 20
    assert args.offset == 0
    assert args.include_archived is False
    assert args.full is False
    assert args.type is None
    assert args.importance_min is None
    assert args.importance_max is None


def test_search_parses_query_and_repeated_tags() -> None:
    args = _parse("search", "distributed", "cache", "--tag", "a", "--tag", "b")

    assert args.memory_command == "search"
    assert args.query == ["distributed", "cache"]
    assert args.tags == ["a", "b"]


def test_get_parses_a_valid_uuid() -> None:
    args = _parse("get", MEMORY_ID.upper())

    assert args.memory_command == "get"
    assert args.memory_id == MEMORY_ID


def test_create_parses_every_flag() -> None:
    args = _parse(
        "create",
        "--type",
        "technical",
        "--content",
        "hello",
        "--tag",
        "a",
        "--tag",
        "b",
        "--importance",
        "7",
        "--metadata",
        '{"category": "devops"}',
        "--shared",
    )

    assert args.memory_command == "create"
    assert args.type == "technical"
    assert args.content == "hello"
    assert args.content_file is None
    assert args.tags == ["a", "b"]
    assert args.importance == 7
    assert args.metadata == {"category": "devops"}
    assert args.shared is True


def test_create_shared_defaults_to_unspecified() -> None:
    # None (not False) lets the interactive flow know it still has to ask.
    assert _parse("create", "--type", "goal").shared is None


def test_update_parses_id_and_changes() -> None:
    args = _parse("update", MEMORY_ID, "--content", "new", "--importance", "3")

    assert args.memory_command == "update"
    assert args.memory_id == MEMORY_ID
    assert args.content == "new"
    assert args.importance == 3
    assert args.tags is None


def test_delete_parses_yes_flag() -> None:
    args = _parse("delete", MEMORY_ID)
    assert args.memory_command == "delete"
    assert args.yes is False

    assert _parse("delete", MEMORY_ID, "--yes").yes is True


def test_tags_parses_type_and_limit() -> None:
    args = _parse("tags", "--type", "goal", "--limit", "10")

    assert args.memory_command == "tags"
    assert args.type == "goal"
    assert args.limit == 10


@pytest.mark.parametrize(
    "argv",
    [
        ("list", "--limit", "51"),
        ("list", "--limit", "0"),
        ("list", "--offset", "-1"),
        ("search", "x", "--importance-min", "0"),
        ("search", "x", "--importance-max", "11"),
        ("get", "not-a-uuid"),
        ("delete", "not-a-uuid"),
        ("search", "x", "--created-after", "not-a-date"),
        ("create", "--metadata", "[1, 2]"),
        ("tags", "--limit", "101"),
    ],
)
def test_invalid_arguments_are_usage_errors(argv: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _parse(*argv)

    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# Filter construction
# ---------------------------------------------------------------------------


def test_filter_construction_maps_every_supported_filter() -> None:
    args = _parse(
        "search",
        "distributed",
        "cache",
        "--type",
        "technical",
        "--tag",
        "lucent",
        "--tag",
        "self-dev",
        "--importance-min",
        "4",
        "--importance-max",
        "9",
        "--created-after",
        "2026-01-01",
        "--created-before",
        "2026-02-01T03:04:05Z",
        "--limit",
        "10",
        "--offset",
        "20",
        "--include-archived",
    )

    assert _search_params(args, query=_query_text(args)) == {
        "limit": 10,
        "offset": 20,
        "query": "distributed cache",
        "type": "technical",
        "tags": ["lucent", "self-dev"],
        "importance_min": 4,
        "importance_max": 9,
        "created_after": "2026-01-01T00:00:00",
        "created_before": "2026-02-01T03:04:05+00:00",
        "include_archived": "true",
    }


def test_list_requests_the_search_endpoint_without_a_query() -> None:
    api = StubApi({"GET": [_search_payload([])]})

    code, _ = _run(["list", "--type", "goal", "--limit", "5"], api=api)

    assert code == 0
    assert len(api.calls) == 1
    call = api.calls[0]
    assert call["method"] == "GET"
    assert call["path"] == "/api/search"
    assert "query" not in call["params"]
    assert call["params"] == {"limit": 5, "offset": 0, "type": "goal"}


def test_search_repeated_tags_reach_the_wire_as_repeated_parameters() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = request.url.params
        return httpx.Response(200, json=_search_payload([]))

    config = _config()
    api = ApiClient(config, transport=httpx.MockTransport(handler))

    out = io.StringIO()
    code = run(
        _parse("search", "redis", "--tag", "a", "--tag", "b", "--include-archived"),
        config,
        client=api,
        stdin=io.StringIO(""),
        stdout=out,
    )

    assert code == 0
    assert seen["params"].get_list("tags") == ["a", "b"]
    assert seen["params"]["include_archived"] == "true"
    assert seen["params"]["query"] == "redis"


# ---------------------------------------------------------------------------
# Truncation versus --full
# ---------------------------------------------------------------------------


LONG_CONTENT = " ".join(f"word{i}" for i in range(120))


def _truncation_setup() -> StubApi:
    memory = _memory(content=LONG_CONTENT, tags=["lucent", "cli"])
    return StubApi(
        {"GET": [_search_payload([memory], total=43, limit=1, has_more=True)]}
    )


def test_list_truncates_content_and_prints_the_exact_next_page_command() -> None:
    api = _truncation_setup()

    code, out = _run(["list", "--limit", "1"], api=api)

    assert code == 0
    assert LONG_CONTENT not in out
    assert "word0" in out
    assert "…" in out
    assert "tags: lucent, cli" in out
    assert "Showing 1 of 43 (offset 0)." in out
    assert "More results exist. Next page:" in out
    assert "lucent-cli memory list --limit 1 --offset 1" in out


def test_search_page_command_preserves_filters_and_quotes_the_query() -> None:
    api = StubApi(
        {"GET": [_search_payload([_memory()], total=9, limit=1, has_more=True)]}
    )

    code, out = _run(
        ["search", "two words", "--tag", "self dev", "--type", "technical", "--limit", "1"],
        api=api,
    )

    assert code == 0
    assert (
        "lucent-cli memory search 'two words' --type technical --tag 'self dev' "
        "--limit 1 --offset 1" in out
    )


def test_full_prints_complete_content_but_still_reports_more_pages() -> None:
    api = _truncation_setup()

    code, out = _run(["list", "--limit", "1", "--full"], api=api)

    assert code == 0
    assert LONG_CONTENT in out
    assert "More results exist. Next page:" in out
    assert out.rstrip().endswith("--offset 1 --full")


def test_last_page_has_no_next_page_hint() -> None:
    api = StubApi({"GET": [_search_payload([_memory()], total=1, limit=20)]})

    code, out = _run(["list"], api=api)

    assert code == 0
    assert "Showing 1 of 1 (offset 0)." in out
    assert "More results exist" not in out


def test_server_truncation_is_disclosed_even_with_full() -> None:
    api = StubApi(
        {
            "GET": [
                _search_payload(
                    [_memory(content="partial body", content_truncated=True)], total=1
                )
            ]
        }
    )

    _, out = _run(["list", "--full"], api=api)

    assert "content truncated by the server" in out
    assert f"memory get {MEMORY_ID}" in out


def test_empty_result_says_so() -> None:
    api = StubApi({"GET": [_search_payload([])]})

    code, out = _run(["search", "nothing"], api=api)

    assert code == 0
    assert "No memories matched." in out


# ---------------------------------------------------------------------------
# JSON envelope
# ---------------------------------------------------------------------------


def test_json_list_has_the_pagination_envelope_and_untruncated_items(
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory = _memory(content=LONG_CONTENT)
    api = StubApi(
        {"GET": [_search_payload([memory], total=43, offset=20, limit=20, has_more=True)]}
    )

    code, human = _run(["list", "--limit", "20", "--offset", "20"], api=api, config=_config(True))

    assert code == 0
    assert human == ""
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"command", "ok", "data"}
    assert payload["command"] == "memory"
    assert payload["ok"] is True
    data = payload["data"]
    assert set(data) == {
        "action",
        "query",
        "items",
        "total_count",
        "offset",
        "limit",
        "has_more",
    }
    assert data["action"] == "list"
    assert data["query"] is None
    assert data["total_count"] == 43
    assert data["offset"] == 20
    assert data["limit"] == 20
    assert data["has_more"] is True
    # JSON is a machine contract: content is exactly what the server returned.
    assert data["items"][0]["content"] == LONG_CONTENT


def test_json_search_carries_the_query(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi({"GET": [_search_payload([_memory()], total=1)]})

    code, _ = _run(["search", "redis", "cache"], api=api, config=_config(True))

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "search"
    assert data["query"] == "redis cache"
    assert data["has_more"] is False
    assert data["items"][0]["id"] == MEMORY_ID


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------


def test_get_prints_one_memory_completely() -> None:
    body = "x" * 5000
    memory = _memory(
        content=body,
        tags=["lucent", "cli"],
        related_memory_ids=[OTHER_ID],
        metadata={"category": "devops", "repo": "kyle/lucent"},
        access_count=7,
        last_accessed_at="2026-12-10T09:00:00+00:00",
    )
    api = StubApi({"GET": [memory]})

    code, out = _run(["get", MEMORY_ID], api=api)

    assert code == 0
    assert api.calls[0]["path"] == f"/api/memories/{MEMORY_ID}"
    assert MEMORY_ID in out
    assert "type:        technical" in out
    assert "importance:  6" in out
    assert "created:     2026-12-01T10:00:00+00:00" in out
    assert "updated:     2026-12-02T11:30:00+00:00" in out
    assert "accessed:    7 times, last 2026-12-10T09:00:00+00:00" in out
    assert "tags:        lucent, cli" in out
    assert f"  - {OTHER_ID}" in out
    assert "metadata:" in out
    assert '"category": "devops"' in out
    assert body in out


def test_get_json_includes_metadata_and_related_ids(
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory = _memory(
        related_memory_ids=[OTHER_ID],
        metadata={"category": "devops"},
    )
    api = StubApi({"GET": [memory]})

    code, _ = _run(["get", MEMORY_ID], api=api, config=_config(True))

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["action"] == "get"
    assert payload["data"]["memory"]["metadata"] == {"category": "devops"}
    assert payload["data"]["memory"]["related_memory_ids"] == [OTHER_ID]


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def test_create_sends_every_flag_in_the_request_body() -> None:
    api = StubApi({"POST": [_memory()]})

    code, out = _run(
        [
            "create",
            "--type",
            "technical",
            "--content",
            "hello",
            "--tag",
            "a",
            "--tag",
            "b",
            "--importance",
            "7",
            "--metadata",
            '{"category": "devops"}',
            "--shared",
        ],
        api=api,
    )

    assert code == 0
    assert api.calls[0]["method"] == "POST"
    assert api.calls[0]["path"] == "/api/memories"
    assert api.calls[0]["json"] == {
        "type": "technical",
        "content": "hello",
        "importance": 7,
        "shared": True,
        "tags": ["a", "b"],
        "metadata": {"category": "devops"},
    }
    assert f"Created memory {MEMORY_ID}" in out
    assert "shared with your organization" in out


def test_create_reads_content_from_piped_stdin() -> None:
    api = StubApi({"POST": [_memory()]})

    code, _ = _run(
        ["create", "--type", "experience"],
        api=api,
        stdin=io.StringIO("line one\nline two\n"),
    )

    assert code == 0
    body = api.calls[0]["json"]
    assert body["content"] == "line one\nline two"
    assert body["importance"] == 5
    assert body["shared"] is False
    assert "tags" not in body


def test_create_reads_content_from_a_file(tmp_path: Any) -> None:
    path = tmp_path / "body.txt"
    path.write_text("from a file\n", encoding="utf-8")
    api = StubApi({"POST": [_memory()]})

    code, _ = _run(
        ["create", "--type", "goal", "--content-file", str(path)], api=api
    )

    assert code == 0
    assert api.calls[0]["json"]["content"] == "from a file"


def test_create_interactively_prompts_and_accepts_a_multiline_body() -> None:
    stdin = FakeTTY(
        "technical\n"
        "My body\n"
        "second line\n"
        ".\n"
        "backend, cli\n"
        "8\n"
        '{"category": "devops"}\n'
        "y\n"
    )
    api = StubApi({"POST": [_memory()]})

    code, out = _run(["create"], api=api, stdin=stdin)

    assert code == 0
    assert "Type (experience/technical/procedural/goal/individual) [experience]: " in out
    assert "Content (finish with a line containing only '.'):" in out
    assert api.calls[0]["json"] == {
        "type": "technical",
        "content": "My body\nsecond line",
        "importance": 8,
        "shared": True,
        "tags": ["backend", "cli"],
        "metadata": {"category": "devops"},
    }


def test_create_interactive_defaults_apply_on_blank_answers() -> None:
    stdin = FakeTTY("\nbody\n.\n\n\n\n\n")
    api = StubApi({"POST": [_memory()]})

    code, _ = _run(["create"], api=api, stdin=stdin)

    assert code == 0
    body = api.calls[0]["json"]
    assert body["type"] == "experience"
    assert body["content"] == "body"
    assert body["importance"] == 5
    assert body["shared"] is False
    assert "tags" not in body
    assert "metadata" not in body


def test_create_without_type_when_piped_is_a_usage_error() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(["create"], api=api, stdin=io.StringIO("body"))

    assert excinfo.value.code == "usage"
    assert "--type" in str(excinfo.value)
    assert api.calls == []


def test_create_rejects_empty_content() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(
            ["create", "--type", "experience", "--content", "   "], api=api
        )

    assert excinfo.value.code == "usage"
    assert "cannot be empty" in str(excinfo.value)
    assert api.calls == []


def test_create_enforces_the_technical_content_cap_locally() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(
            ["create", "--type", "technical", "--content", "x" * 12_001], api=api
        )

    message = str(excinfo.value)
    assert excinfo.value.code == "content_too_large"
    assert "12,001 characters" in message
    assert "12,000-character limit" in message
    assert "technical memories" in message
    assert "40,000" in message  # the absolute ceiling is named too
    assert api.calls == []


def test_create_enforces_the_absolute_cap_for_other_types() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(
            ["create", "--type", "experience", "--content", "x" * 40_001], api=api
        )

    message = str(excinfo.value)
    assert excinfo.value.code == "content_too_large"
    assert "40,001 characters" in message
    assert "40,000-character limit" in message


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def test_update_fetches_the_record_then_patches_the_changes() -> None:
    api = StubApi(
        {
            "GET": [_memory()],
            "PATCH": [_memory(content="new")],
        }
    )

    code, out = _run(
        [
            "update",
            MEMORY_ID,
            "--content",
            "new",
            "--tag",
            "x",
            "--importance",
            "4",
        ],
        api=api,
    )

    assert code == 0
    assert api.calls[0]["method"] == "GET"
    assert api.calls[0]["path"] == f"/api/memories/{MEMORY_ID}"
    assert api.calls[1]["method"] == "PATCH"
    assert api.calls[1]["json"] == {
        "content": "new",
        "tags": ["x"],
        "importance": 4,
    }
    assert f"Updated memory {MEMORY_ID} (content, importance, tags)." in out


def test_update_checks_content_against_the_stored_type() -> None:
    api = StubApi({"GET": [_memory(memory_type="technical")]})

    with pytest.raises(CliError) as excinfo:
        _run(
            ["update", MEMORY_ID, "--content", "x" * 12_001], api=api
        )

    assert excinfo.value.code == "content_too_large"
    assert "12,000-character limit for technical memories" in str(excinfo.value)
    assert [call["method"] for call in api.calls] == ["GET"]


def test_update_with_no_changes_is_a_usage_error() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(["update", MEMORY_ID], api=api)

    assert excinfo.value.code == "usage"
    assert "Nothing to update" in str(excinfo.value)
    assert api.calls == []


def test_update_json_returns_the_updated_memory(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi(
        {"GET": [_memory()], "PATCH": [_memory(importance=9)]}
    )

    code, _ = _run(
        ["update", MEMORY_ID, "--importance", "9"], api=api, config=_config(True)
    )

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["action"] == "update"
    assert data["memory"]["importance"] == 9


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


def test_delete_refuses_without_a_terminal_or_yes() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(["delete", MEMORY_ID], api=api, stdin=io.StringIO(""))

    assert excinfo.value.code == "confirmation_required"
    assert "--yes" in str(excinfo.value)
    assert api.calls == []


def test_delete_requires_confirmation_even_on_a_terminal() -> None:
    api = StubApi({})

    with pytest.raises(CliError) as excinfo:
        _run(["delete", MEMORY_ID], api=api, stdin=FakeTTY("n\n"))

    assert excinfo.value.code == "cancelled"
    assert "not deleted" in str(excinfo.value)
    assert api.calls == []


def test_delete_confirmed_interactively_calls_the_endpoint() -> None:
    api = StubApi({"DELETE": [{"success": True}]})

    code, out = _run(["delete", MEMORY_ID], api=api, stdin=FakeTTY("y\n"))

    assert code == 0
    assert api.calls[0]["method"] == "DELETE"
    assert api.calls[0]["path"] == f"/api/memories/{MEMORY_ID}"
    assert "soft delete" in out
    assert "retained in the database" in out


def test_delete_confirmation_prompt_states_the_soft_delete() -> None:
    prompts: list[str] = []
    api = StubApi({"DELETE": [{"success": True}]})

    code, _ = _run(
        ["delete", MEMORY_ID],
        api=api,
        confirm=lambda question: prompts.append(question) or True,
    )

    assert code == 0
    assert len(prompts) == 1
    assert "Soft-delete memory" in prompts[0]
    assert "retained" in prompts[0]


def test_delete_confirm_hook_declining_makes_no_request() -> None:
    api = StubApi({})

    with pytest.raises(CliError):
        _run(["delete", MEMORY_ID], api=api, confirm=lambda question: False)

    assert api.calls == []


def test_delete_yes_skips_confirmation() -> None:
    api = StubApi({"DELETE": [{"success": True}]})

    code, out = _run(["delete", MEMORY_ID, "--yes"], api=api)

    assert code == 0
    assert "Deleted memory" in out


def test_delete_json_reports_a_soft_delete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi({"DELETE": [{"success": True}]})

    code, _ = _run(
        ["delete", MEMORY_ID, "--yes"], api=api, config=_config(True)
    )

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data == {
        "action": "delete",
        "id": MEMORY_ID,
        "deleted": True,
        "soft_delete": True,
    }


# ---------------------------------------------------------------------------
# tags
# ---------------------------------------------------------------------------


def test_tags_passes_filters_and_renders_aligned_counts() -> None:
    api = StubApi(
        {
            "GET": [
                {
                    "tags": [
                        {"tag": "lucent", "count": 12},
                        {"tag": "cli", "count": 3},
                    ],
                    "total_count": 2,
                }
            ]
        }
    )

    code, out = _run(["tags", "--type", "technical", "--limit", "10"], api=api)

    assert code == 0
    assert api.calls[0]["path"] == "/api/memories/tags/list"
    assert api.calls[0]["params"] == {"limit": 10, "type": "technical"}
    assert "12  lucent" in out
    assert " 3  cli" in out
    assert "2 tags shown" in out


def test_tags_json_uses_the_pagination_envelope(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = StubApi(
        {
            "GET": [
                {"tags": [{"tag": "lucent", "count": 12}], "total_count": 1}
            ]
        }
    )

    code, _ = _run(["tags"], api=api, config=_config(True))

    assert code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data == {
        "action": "tags",
        "items": [{"tag": "lucent", "count": 12}],
        "total_count": 1,
        "offset": 0,
        "limit": 50,
        "has_more": False,
    }


def test_tags_at_the_limit_says_more_may_exist() -> None:
    tags = [{"tag": f"tag{i}", "count": i + 1} for i in range(2)]
    api = StubApi({"GET": [{"tags": tags, "total_count": 2}]})

    _, out = _run(["tags", "--limit", "2"], api=api)

    assert "--limit cap of 2" in out
    assert "more may exist" in out


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def test_unknown_action_is_a_usage_error() -> None:
    api = StubApi({})
    args = argparse.Namespace(memory_command="bogus")

    with pytest.raises(CliError) as excinfo:
        run(args, _config(), client=api, stdin=io.StringIO(""), stdout=io.StringIO())

    assert excinfo.value.code == "usage"
