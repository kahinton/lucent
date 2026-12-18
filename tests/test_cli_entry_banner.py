"""Tests for the REPL entry banner and its suppression rules.

The banner exists because a bare ``lucent-cli`` used to open with nothing but a
cursor: no identity, no host, no session, and no sign that ``/help`` existed.
It is a terminal affordance, so most of what is pinned here is *where it must
not appear* — a pipe and ``--json`` must stay byte-clean — plus the two things
it must never do: imply a signed-in identity that is not there, and print the
credential.
"""

from __future__ import annotations

import io
import re
from typing import Any

from lucent import __version__
from lucent.cli.client import ApiAuthError, ApiError
from lucent.cli.commands.chat import (
    SessionResolution,
    _banner_for,
    _identity_text,
    _session_title,
)
from lucent.cli.config import CliConfig
from lucent.cli.render import (
    BANNER_AFFORDANCE,
    BANNER_MIN_WIDTH,
    BannerInfo,
    Renderer,
    banner_lines,
)
from lucent.cli.repl import Repl

#: Anything that draws a border. The banner uses none, at any width.
BOX_CHARS = "╭╮╰╯│─═┌┐└┘├┤┬┴┼"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class TtyBuffer(io.StringIO):
    """A StringIO that claims to be a terminal."""

    def isatty(self) -> bool:  # noqa: D102 - test double
        return True


class FakeApi:
    """The slice of the chat API the banner is allowed to touch."""

    def __init__(
        self,
        *,
        identity: dict[str, Any] | None = None,
        identity_error: Exception | None = None,
        sessions: list[dict[str, Any]] | None = None,
        sessions_error: Exception | None = None,
        submit: Any = None,
    ) -> None:
        self._identity = identity
        self._identity_error = identity_error
        self._sessions = sessions or []
        self._sessions_error = sessions_error
        self._submit = submit
        self.identity_calls = 0
        self.list_calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    def identity(self) -> dict[str, Any] | None:
        self.identity_calls += 1
        if self._identity_error is not None:
            raise self._identity_error
        return self._identity

    def list_sessions(self, **kwargs: Any) -> Any:
        self.list_calls.append(kwargs)
        if self._sessions_error is not None:
            raise self._sessions_error
        return {"items": self._sessions}

    def submit_turn(self, **kwargs: Any):
        return iter(self._submit or [])

    def cancel_turn(self, turn_id: str) -> None:
        self.cancelled.append(turn_id)


def _info(**overrides: Any) -> BannerInfo:
    base: dict[str, Any] = {
        "version": __version__,
        "host": "http://127.0.0.1:8766",
        "identity": "signed in as Kyle <kyle@example.com>",
        "agent": "lucent-dev",
        "model": "claude-sonnet-4-5",
        "session_id": "3f2a1c9d-aaaa-bbbb-cccc-000000000000",
        "session_created": True,
        "session_title": None,
    }
    base.update(overrides)
    return BannerInfo(**base)


def _renderer(
    *, interactive: bool, color: bool = False, width: int = 0
) -> tuple[Renderer, io.StringIO]:
    stream: io.StringIO = (
        TtyBuffer() if interactive else io.StringIO()
    )
    renderer = Renderer(stream, color=color, width=width, interactive=interactive)
    return renderer, stream


def _lines_input(lines: list[str]):
    remaining = list(lines)

    def read() -> str:
        if not remaining:
            raise EOFError
        return remaining.pop(0)

    return read


def _make_repl(
    api: FakeApi,
    *,
    lines: list[str] | None = None,
    json_mode: bool = False,
    interactive: bool = True,
    banner: BannerInfo | None = None,
) -> tuple[Repl, io.StringIO]:
    renderer, stream = _renderer(interactive=interactive, color=False, width=0)
    repl = Repl(
        api=api,
        session_id="3f2a1c9d-aaaa-bbbb-cccc-000000000000",
        renderer=renderer,
        out=stream,
        err=io.StringIO(),
        input_fn=_lines_input(lines or []),
        interactive=interactive,
        json_mode=json_mode,
        banner=banner,
        enable_history=False,
    )
    return repl, stream


# ---------------------------------------------------------------------------
# What the header states
# ---------------------------------------------------------------------------


def test_banner_states_version_host_identity_agent_model_and_session() -> None:
    lines = banner_lines(_info())

    assert lines[0].startswith(f"Lucent {__version__}")
    assert "http://127.0.0.1:8766" in lines[0]
    assert lines[1] == "signed in as Kyle <kyle@example.com>"
    assert "agent lucent-dev" in lines[2]
    assert "model claude-sonnet-4-5" in lines[2]
    assert lines[3].startswith("session NEW 3f2a1c9d")
    assert lines[4] == BANNER_AFFORDANCE


def test_banner_is_four_facts_plus_one_affordance() -> None:
    assert len(banner_lines(_info())) == 5


def test_affordance_line_teaches_help_exit_and_multiline() -> None:
    line = banner_lines(_info())[-1]

    assert "/help for commands" in line
    assert "Ctrl-D to exit" in line
    assert "multi-line" in line
    # Both continuation forms the REPL actually accepts are named.
    assert "\\" in line
    assert '"""' in line


def test_banner_says_not_signed_in_and_implies_nothing_else() -> None:
    lines = banner_lines(_info(identity=None))

    assert "not signed in" in lines[1]
    assert "lucent-cli auth login" in lines[1]
    assert not any("signed in as" in line for line in lines)


def test_banner_distinguishes_new_from_resumed_and_names_a_known_title() -> None:
    new = banner_lines(_info(session_created=True, session_title=None))[3]
    resumed = banner_lines(
        _info(session_created=False, session_title="Deploy plan")
    )[3]

    assert new.startswith("session NEW")
    assert resumed.startswith("session RESUMED")
    # Both carry the short id, so the conversation is identifiable either way.
    assert "3f2a1c9d" in new
    assert "3f2a1c9d" in resumed
    assert '"Deploy plan"' in resumed
    assert "Deploy plan" not in new


def test_banner_shows_profile_defaults_when_agent_and_model_are_unset() -> None:
    line = banner_lines(_info(agent=None, model=None))[2]

    assert "agent (profile default)" in line
    assert "model (profile default)" in line


def test_banner_never_draws_a_box() -> None:
    for width in (0, 40, 80, 200):
        text = "\n".join(banner_lines(_info(session_title="t"), width=width))
        assert not any(char in text for char in BOX_CHARS)


# ---------------------------------------------------------------------------
# Styling and narrow terminals
# ---------------------------------------------------------------------------


def test_banner_is_dim_on_a_wide_terminal() -> None:
    renderer, stream = _renderer(interactive=True, color=True, width=100)

    renderer.banner(_info())
    lines = stream.getvalue().splitlines()

    assert len(lines) == 5
    assert all(line.startswith("\x1b[2m") for line in lines)
    assert all(line.endswith("\x1b[0m") for line in lines)


def test_banner_degrades_to_plain_text_in_a_narrow_terminal() -> None:
    width = BANNER_MIN_WIDTH - 20
    renderer, stream = _renderer(interactive=True, color=True, width=width)

    renderer.banner(
        _info(session_title="A long conversation title that must be clipped")
    )
    out = stream.getvalue()

    assert "\x1b" not in out
    lines = out.splitlines()
    assert len(lines) == 5
    assert all(len(line) <= width for line in lines)
    assert not any(char in out for char in BOX_CHARS)
    # A clipped title keeps its closing quote: the line is still one field.
    assert lines[3].endswith('…"')
    assert lines[3].count('"') == 2


def test_a_title_with_no_room_is_dropped_rather_than_left_unbalanced() -> None:
    line = banner_lines(
        _info(session_created=False, session_title="Deploy plan"), width=24
    )[3]

    assert len(line) <= 24
    assert line.count('"') in (0, 2)


def test_banner_keeps_every_line_within_a_wide_terminal_too() -> None:
    width = 120
    renderer, stream = _renderer(interactive=True, color=True, width=width)

    renderer.banner(_info(session_title="x" * 400))

    for line in stream.getvalue().splitlines():
        assert len(_ANSI_RE.sub("", line)) <= width


# ---------------------------------------------------------------------------
# Suppression: pipes and --json stay byte-clean
# ---------------------------------------------------------------------------


def test_banner_is_suppressed_when_stdout_is_not_a_tty() -> None:
    renderer, stream = _renderer(interactive=False, color=True, width=100)

    renderer.banner(_info())

    assert stream.getvalue() == ""


def test_repl_prints_no_banner_into_piped_output() -> None:
    repl, stream = _make_repl(
        FakeApi(), lines=["/quit"], interactive=False, banner=_info()
    )

    assert repl.run() == 0
    assert stream.getvalue() == ""


def test_banner_is_suppressed_in_json_mode() -> None:
    repl, stream = _make_repl(
        FakeApi(), lines=[], json_mode=True, interactive=True, banner=_info()
    )

    assert repl.run() == 0
    output = stream.getvalue()

    assert "Lucent" not in output
    assert "\x1b" not in output


def test_banner_is_printed_before_the_first_prompt() -> None:
    repl, stream = _make_repl(
        FakeApi(), lines=["/quit"], interactive=True, banner=_info()
    )

    assert repl.run() == 0
    output = stream.getvalue()

    assert output.startswith(f"Lucent {__version__}")
    assert output.index("Lucent ") < output.index(Repl.PROMPT)


def test_one_shot_run_prints_no_banner() -> None:
    repl, stream = _make_repl(FakeApi(), interactive=True, banner=_info())

    assert repl.run_once("hello") == 0
    assert "Lucent" not in stream.getvalue()


# ---------------------------------------------------------------------------
# What the command resolves for the banner
# ---------------------------------------------------------------------------


def test_banner_for_is_skipped_when_nobody_will_read_it() -> None:
    api = FakeApi(identity={"email": "kyle@example.com"})
    config = CliConfig(host="http://test", api_key="hs_secret")
    resolution = SessionResolution("abc", created=True)

    assert (
        _banner_for(
            api=api,
            config=config,
            resolution=resolution,
            agent=None,
            model=None,
            interactive=False,
        )
        is None
    )
    json_config = CliConfig(host="http://test", api_key="hs_secret", output="json")
    assert (
        _banner_for(
            api=api,
            config=json_config,
            resolution=resolution,
            agent=None,
            model=None,
            interactive=True,
        )
        is None
    )
    # No lookup was spent on a header that cannot be printed.
    assert api.identity_calls == 0


def test_banner_for_names_the_signed_in_identity_and_never_prints_the_key() -> None:
    api = FakeApi(identity={"display_name": "Kyle", "email": "kyle@example.com"})

    info = _banner_for(
        api=api,
        config=CliConfig(host="http://test", api_key="hs_secret_value"),
        resolution=SessionResolution("abc", created=True),
        agent="lucent-dev",
        model="m1",
        interactive=True,
    )

    assert info is not None
    assert info.identity == "signed in as Kyle <kyle@example.com>"
    assert info.session_created is True
    assert "hs_secret_value" not in "\n".join(banner_lines(info))


def test_identity_is_absent_without_a_stored_key() -> None:
    api = FakeApi(identity={"email": "kyle@example.com"})

    assert _identity_text(api, CliConfig(host="http://test")) is None
    assert api.identity_calls == 0


def test_identity_is_reported_as_unexposed_when_the_scope_hides_it() -> None:
    api = FakeApi(identity=None)

    text = _identity_text(api, CliConfig(host="http://test", api_key="hs_key"))

    assert text == "signed in (cli key; identity is not exposed by this server)"


def test_rejected_key_is_not_presented_as_signed_in() -> None:
    api = FakeApi(identity_error=ApiAuthError("revoked", status_code=401))

    assert _identity_text(api, CliConfig(host="http://test", api_key="hs_key")) is None


def test_resumed_session_title_is_read_without_changing_the_choice() -> None:
    api = FakeApi(
        sessions=[{"id": "other"}, {"id": "mine", "title": "Deploy plan"}]
    )

    assert _session_title(api, "mine") == "Deploy plan"
    # Display only: one bounded listing, no pointer or session mutation here.
    assert api.list_calls == [{"kind": "chat", "limit": 25}]


def test_title_lookup_failure_is_swallowed() -> None:
    api = FakeApi(sessions_error=ApiError("down", status_code=503))

    assert _session_title(api, "mine") is None


def test_banner_for_resolves_a_resumed_title_from_the_server_listing() -> None:
    api = FakeApi(sessions=[{"id": "abc", "title": "Old work"}])

    info = _banner_for(
        api=api,
        config=CliConfig(host="http://test", api_key="hs_key"),
        resolution=SessionResolution("abc", created=False),
        agent=None,
        model=None,
        interactive=True,
    )

    assert info is not None
    assert info.session_created is False
    assert info.session_title == "Old work"
    assert banner_lines(info)[3].startswith("session RESUMED abc")
    assert '"Old work"' in banner_lines(info)[3]


def test_a_new_session_does_not_ask_the_server_for_a_title() -> None:
    api = FakeApi(sessions=[{"id": "abc", "title": "Old work"}])

    info = _banner_for(
        api=api,
        config=CliConfig(host="http://test", api_key="hs_key"),
        resolution=SessionResolution("abc", created=True),
        agent=None,
        model=None,
        interactive=True,
    )

    assert info is not None
    assert info.session_title is None
    assert api.list_calls == []
