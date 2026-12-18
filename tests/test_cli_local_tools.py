"""The CLI half of the local tool bridge: confinement, listing, and answers.

The server never touches the user's filesystem. It emits a
``tool_execution_request`` and waits for this client to post a result to
``/api/chat/interactions/{id}/tool-result``. Everything that decides *what* the
client may read therefore lives client-side, and these tests are the proof:

* path confinement — ``..``, absolute escapes, symlinks out of the root, and
  the sibling-prefix case (``/tmp/root`` vs ``/tmp/root-evil``) that a naive
  prefix check lets through;
* the listing format — sorted names, trailing ``/`` on directories, the
  200-entry cap with an explicit ``... (N more)`` line;
* every answer shape — approval posts the real listing, refusal/EOF posts
  ``ERROR: refused by user``, a non-interactive run executes nothing and says
  why, and no grant at all reports the tool as unavailable.

No live server is involved: the REPL is driven with a fake transport that
records the result posts, which is exactly the wire the contract fixes.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from lucent.cli.config import CliConfig, resolve_config, save_profile_default
from lucent.cli.errors import ConfigError
from lucent.cli.local_tools import (
    MAX_LISTING_ENTRIES,
    LocalToolError,
    local_list_directory,
    resolve_under_root,
)
from lucent.cli.main import build_parser
from lucent.cli.render import Renderer
from lucent.cli.repl import Repl

# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


def make_tree(tmp_path: Path) -> Path:
    """A granted root with a nested directory, files, and an outside sibling."""
    root = tmp_path / "root"
    (root / "nested").mkdir(parents=True)
    (root / "a.txt").write_text("a", encoding="utf-8")
    (root / "b.txt").write_text("b", encoding="utf-8")
    (root / "zeta").mkdir()
    return root


class FakeApi:
    """Records tool-result posts; no turn submission is needed here."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, str, Any]] = []

    def _request(self, method: str, path: str, *, json: Any = None) -> Any:
        self.posts.append((method, path, json))
        return {"status": "resolved"}


class Lines:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)

    def __call__(self) -> str:
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


def make_repl(
    api: FakeApi,
    *,
    local_root: str | None,
    lines: list[str] | None = None,
    interactive: bool = True,
    json_mode: bool = False,
) -> tuple[Repl, io.StringIO, io.StringIO]:
    out = io.StringIO()
    err = io.StringIO()
    renderer = Renderer(out, color=False, width=0, interactive=interactive)
    repl = Repl(
        api=api,
        session_id="sess-1",
        renderer=renderer,
        out=out,
        err=err,
        input_fn=Lines(lines or []),
        interactive=interactive,
        json_mode=json_mode,
        local_root=local_root,
        enable_history=False,
    )
    return repl, out, err


def request_event(
    path: str,
    *,
    tool: str = "local_list_directory",
    request_id: str = "int-1",
) -> dict[str, Any]:
    """The landed server's event: ``pending.public()`` names, the wire truth."""
    return {
        "type": "tool_execution_request",
        "request_id": request_id,
        "tool": tool,
        "input": {"path": path},
        "session_id": "sess-1",
        "turn_id": "turn-1",
    }


# ---------------------------------------------------------------------------
# Path confinement
# ---------------------------------------------------------------------------


def test_root_itself_is_allowed(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    assert resolve_under_root(str(root), str(root)) == root.resolve()


def test_nested_directory_is_allowed(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    assert resolve_under_root(str(root), "nested") == (root / "nested").resolve()


def test_dotdot_traversal_out_of_root_is_refused(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(LocalToolError):
        resolve_under_root(str(root), "../outside")


def test_absolute_path_out_of_root_is_refused(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(LocalToolError):
        resolve_under_root(str(root), str(outside))


def test_symlink_pointing_outside_root_is_refused(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(LocalToolError):
        resolve_under_root(str(root), "link")


def test_sibling_with_shared_prefix_is_refused(tmp_path: Path) -> None:
    """The classic commonpath bug: /tmp/root must not admit /tmp/root-evil."""
    root = make_tree(tmp_path)
    evil = tmp_path / "root-evil"
    evil.mkdir()
    with pytest.raises(LocalToolError):
        resolve_under_root(str(root), str(evil))
    # And from the other side: an evil root must not admit ``root`` either.
    with pytest.raises(LocalToolError):
        resolve_under_root(str(evil), str(root))


def test_missing_root_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LocalToolError):
        resolve_under_root(str(tmp_path / "absent"), ".")


# ---------------------------------------------------------------------------
# The listing
# ---------------------------------------------------------------------------


def test_listing_sorts_names_and_marks_directories(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    listing = local_list_directory(str(root), str(root))
    assert listing.splitlines() == ["a.txt", "b.txt", "nested/", "zeta/"]


def test_listing_nested_path_is_relative_to_root(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    assert local_list_directory(".", str(root)).splitlines()[0] == "a.txt"


def test_listing_caps_at_200_with_an_explicit_more_line(tmp_path: Path) -> None:
    root = tmp_path / "many"
    root.mkdir()
    for index in range(MAX_LISTING_ENTRIES + 5):
        (root / f"f{index:03d}.txt").write_text("", encoding="utf-8")
    lines = local_list_directory(str(root), str(root)).splitlines()
    assert len(lines) == MAX_LISTING_ENTRIES + 1
    assert lines[-1] == "... (5 more)"


def test_listing_of_empty_directory_is_explicit(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    assert local_list_directory(".", str(root)) == "(empty directory)"


def test_escape_returns_error_string_not_an_exception(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    result = local_list_directory(str(outside), str(root))
    assert result.startswith("ERROR: ")


def test_unreadable_path_returns_error_string(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    result = local_list_directory("does-not-exist", str(root))
    assert result.startswith("ERROR: ")


# ---------------------------------------------------------------------------
# REPL answers
# ---------------------------------------------------------------------------


def test_refusal_posts_the_error_result_and_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_tree(tmp_path)
    api = FakeApi()
    repl, out, _ = make_repl(api, local_root=str(root), lines=["n"])

    def forbidden(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("refusal must not execute the tool")

    monkeypatch.setattr("lucent.cli.repl.local_list_directory", forbidden)
    repl._answer_interaction(request_event(str(root)))

    assert api.posts == [
        (
            "POST",
            "/api/chat/interactions/int-1/tool-result",
            {"result": "ERROR: refused by user"},
        )
    ]
    assert "Local tool: local_list_directory" in out.getvalue()
    assert f"path: {root}" in out.getvalue()
    assert f"root: {root}" in out.getvalue()


def test_empty_input_and_eof_post_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_tree(tmp_path)
    monkeypatch.setattr(
        "lucent.cli.repl.local_list_directory",
        lambda *a, **k: pytest.fail("empty answer must not execute"),
    )

    for lines in ([""], []):
        api = FakeApi()
        repl, _, _ = make_repl(api, local_root=str(root), lines=lines)
        repl._answer_interaction(request_event(str(root)))
        assert api.posts[0][2] == {"result": "ERROR: refused by user"}


def test_approval_posts_the_real_listing(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    api = FakeApi()
    repl, _, _ = make_repl(api, local_root=str(root), lines=["y"])
    repl._answer_interaction(request_event("nested"))

    assert len(api.posts) == 1
    method, path, body = api.posts[0]
    assert method == "POST"
    assert path == "/api/chat/interactions/int-1/tool-result"
    assert body["result"] == local_list_directory("nested", str(root))
    # The confinement check ran client-side against the granted root.
    assert body["result"] != "" and not body["result"].startswith("ERROR: ")


def test_root_escape_is_denied_by_the_client_not_the_model(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("no", encoding="utf-8")
    api = FakeApi()
    repl, _, _ = make_repl(api, local_root=str(root), lines=["y"])

    repl._answer_interaction(request_event(str(outside)))

    assert api.posts[0][2]["result"].startswith("ERROR: ")
    assert "secret" not in api.posts[0][2]["result"]


def test_non_interactive_run_executes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_tree(tmp_path)
    monkeypatch.setattr(
        "lucent.cli.repl.local_list_directory",
        lambda *a, **k: pytest.fail("a non-TTY run must never execute"),
    )
    for json_mode in (False, True):
        api = FakeApi()
        repl, _, _ = make_repl(
            api, local_root=str(root), lines=["y"], interactive=False, json_mode=json_mode
        )
        # Even a supplied "y" must not be read: there is no prompt surface.
        repl._answer_interaction(request_event(str(root)))
        assert api.posts[0][2] == {
            "result": "ERROR: no interactive client to approve this"
        }


def test_json_mode_turn_wiring_executes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The event branch is wired into the turn loop, not just the prompt path."""
    root = make_tree(tmp_path)
    monkeypatch.setattr(
        "lucent.cli.repl.local_list_directory",
        lambda *a, **k: pytest.fail("--json must never execute"),
    )
    api = FakeApi()

    def submit_turn(**kwargs: Any):
        yield {"type": "session", "session_id": "sess-1", "turn_id": "turn-1"}, None
        yield request_event(str(root), request_id="int-json"), 1
        yield {"type": "turn_finished", "turn_id": "turn-1", "status": "completed"}, None
        yield {"type": "done"}, None

    api.submit_turn = submit_turn  # type: ignore[attr-defined]
    repl, out, _ = make_repl(api, local_root=str(root), interactive=False, json_mode=True)
    assert repl.run_once("list it") == 0
    assert api.posts[0][1] == "/api/chat/interactions/int-json/tool-result"
    assert api.posts[0][2] == {
        "result": "ERROR: no interactive client to approve this"
    }
    assert "no interactive client" not in out.getvalue()  # result is wire-only


def test_missing_root_reports_the_tool_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "lucent.cli.repl.local_list_directory",
        lambda *a, **k: pytest.fail("no grant must not execute"),
    )
    api = FakeApi()
    repl, _, _ = make_repl(api, local_root=None, lines=["y"])
    repl._answer_interaction(request_event("/tmp"))

    result = api.posts[0][2]["result"]
    assert result.startswith("ERROR: ")
    assert "unavailable" in result


def test_contract_key_names_are_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the CLI reads ``request_id``/``input`` and nothing else.

    ``interaction_id``/``arguments`` belong to an older drafted contract the
    server never emitted. An event carrying *only* those legacy names must be
    ignored: if a future change reintroduces either read, this prompt runs the
    tool (or posts an answer) and the test goes red.
    """
    root = make_tree(tmp_path)
    monkeypatch.setattr(
        "lucent.cli.repl.local_list_directory",
        lambda *a, **k: pytest.fail("legacy key names must not drive execution"),
    )
    api = FakeApi()
    repl, out, _ = make_repl(api, local_root=str(root), lines=["y"])

    repl._answer_interaction(
        {
            "type": "tool_execution_request",
            "interaction_id": "int-legacy",
            "tool": "local_list_directory",
            "arguments": {"path": str(root)},
            "session_id": "sess-1",
            "turn_id": "turn-1",
        }
    )

    assert api.posts == []
    assert "Local tool:" not in out.getvalue()


# ---------------------------------------------------------------------------
# Configuration and wiring
# ---------------------------------------------------------------------------


def test_local_root_defaults_to_none(tmp_path: Path) -> None:
    config = resolve_config(env={}, config_file=tmp_path / "absent.toml")
    assert config.local_root is None


def test_local_root_reads_from_the_profile(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[profiles.default]\nlocal_root = "/tmp/allowed"\n', encoding="utf-8"
    )
    config = resolve_config(env={}, config_file=path)
    assert config.local_root == "/tmp/allowed"


def test_save_profile_default_cannot_write_local_root(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        save_profile_default(
            "local_root", "/tmp/allowed", path=tmp_path / "config.toml"
        )


def test_public_dict_exposes_the_grant_but_never_the_key() -> None:
    config = CliConfig(
        host="http://test", api_key="hs_secret", local_root="/tmp/allowed"
    )
    public = config.public_dict()
    assert public["local_root"] == "/tmp/allowed"
    assert public["api_key_configured"] is True
    assert "hs_secret" not in repr(public)


def test_local_root_flag_parses_on_either_side_of_the_command() -> None:
    parser = build_parser()
    assert parser.parse_args(["--local-root", "/tmp/a", "chat"]).local_root == (
        "/tmp/a"
    )
    assert parser.parse_args(["chat", "--local-root", "/tmp/a"]).local_root == (
        "/tmp/a"
    )
