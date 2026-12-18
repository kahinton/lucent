"""Unit tests for the ``lucent-cli browse`` container.

These tests never need a terminal: :class:`~lucent.cli.browse.BrowseState` is
the whole decision surface, and the prompt_toolkit application is driven with
a pipe input and a dummy output for the key contracts. The pty test in
``test_cli_browse_pty.py`` covers the real terminal and the real restore.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lucent.cli import browse
from lucent.cli import commands as command_modules
from lucent.cli.commands import browse as browse_command
from lucent.cli.config import CliConfig
from lucent.cli.panes import (
    Pane,
    PlaceholderPane,
    UnavailablePane,
    build_panes,
    lazy_pane,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: A fixed wall clock so the footer's HH:MM:SS is deterministic.
FIXED_WALL = 1_700_000_000.0
FIXED_STAMP = time.strftime("%H:%M:%S", time.localtime(FIXED_WALL))


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakePane:
    """A pane whose behaviour each test controls, recording its calls."""

    def __init__(
        self,
        title: str,
        *,
        lines: list[str] | None = None,
        status: str = "ready",
        refresh_seconds: float | None = None,
        load_error: str | None = None,
        render_error: str | None = None,
    ) -> None:
        self.key = title.lower().replace(" ", "-")
        self.title = title
        self.lines = list(lines if lines is not None else [f"{title} body"])
        self._status = status
        self.refresh_seconds = refresh_seconds
        self.load_error = load_error
        self.render_error = render_error
        self.loads = 0
        self.renders = 0

    def load(self) -> None:
        self.loads += 1
        if self.load_error is not None:
            raise RuntimeError(self.load_error)

    def render(self, width: int) -> list[str]:
        self.renders += 1
        if self.render_error is not None:
            raise RuntimeError(self.render_error)
        return list(self.lines)

    def status(self) -> str:
        return self._status


class Clock:
    """A monotonic clock the test advances by hand."""

    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def make_state(*panes: Pane, clock: Clock | None = None) -> browse.BrowseState:
    return browse.BrowseState(
        list(panes),
        monotonic=clock or Clock(),
        wall=lambda: FIXED_WALL,
    )


def drive_keys(keys: str, panes: list[Pane]) -> browse.BrowseState:
    """Run the real application with *keys* already in its input pipe."""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe_input:
        app, state = browse.build_application(
            panes=panes,
            input=pipe_input,
            output=DummyOutput(),
            monotonic=Clock(),
            wall=lambda: FIXED_WALL,
        )
        pipe_input.send_text(keys)
        app.run()
    return state


# ---------------------------------------------------------------------------
# Pane protocol and registry
# ---------------------------------------------------------------------------


def test_placeholder_pane_satisfies_the_protocol() -> None:
    pane = PlaceholderPane()
    assert isinstance(pane, Pane)
    assert pane.key == "activity"
    assert pane.title == "Activity"
    assert pane.refresh_seconds is None
    pane.load()
    lines = pane.render(80)
    assert lines, "a pane with nothing to draw is a blank screen, not a pane"
    assert any("Activity" in line for line in lines)
    assert isinstance(pane.status(), str)


def test_registry_is_the_real_tab_set_in_the_defined_order() -> None:
    """No scaffold tab, and the order a user sees is the order asserted here."""
    panes = build_panes()
    assert [pane.title for pane in panes] == [
        "Activity",
        "Requests",
        "Memories",
        "Handoffs",
        "Definitions",
    ]
    assert [pane.key for pane in panes] == [
        "activity",
        "requests",
        "memories",
        "handoffs",
        "definitions",
    ]


def test_no_two_registered_panes_share_a_key_or_a_title() -> None:
    """The duplicate ``Activity`` tab came from a shared key+title pair."""
    panes = build_panes()
    keys = [pane.key for pane in panes]
    titles = [pane.title for pane in panes]
    assert len(keys) == len(set(keys)), f"duplicate pane key in {keys}"
    assert len(titles) == len(set(titles)), f"duplicate tab title in {titles}"
    # The tab bar itself, not just the objects: one Activity, once.
    wide = browse.BrowseState(panes, monotonic=Clock(), wall=lambda: FIXED_WALL)
    assert wide.tab_text(200).count("Activity") == 1


def test_build_panes_threads_the_resolved_config_into_each_panes_client() -> None:
    """``--host`` must reach the pane, not stop at the command surface."""
    config = CliConfig(host="http://other.example:9999")
    panes = build_panes(config=config)
    assert panes, "the registry builds the real tab set"
    for pane in panes:
        client = getattr(pane, "_client", None)  # noqa: SLF001 — the injection seam
        assert client is not None, f"{pane.key} would resolve its own host"
        assert client.config.host == "http://other.example:9999"


def test_a_no_argument_factory_still_builds_when_a_config_is_given() -> None:
    config = CliConfig(host="http://other.example:9999")
    panes = build_panes([PlaceholderPane], config=config)
    assert isinstance(panes[0], PlaceholderPane)


def test_a_factory_that_declares_config_receives_it_instead_of_a_client() -> None:
    seen: list[object] = []

    class ConfiguredPane(FakePane):
        def __init__(self, *, config: object = None) -> None:
            super().__init__("Configured")
            seen.append(config)

    config = CliConfig(host="http://other.example:9999")
    panes = build_panes([ConfiguredPane], config=config)
    assert isinstance(panes[0], ConfiguredPane)
    assert seen == [config]


def test_the_browse_command_hands_the_resolved_config_to_the_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_run_browse(**kwargs: object) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr("lucent.cli.browse.run_browse", fake_run_browse)
    config = CliConfig(host="http://other.example:9999")
    assert browse_command.run(argparse.Namespace(), config) == 0
    assert seen.get("config") is config


def test_a_factory_that_raises_becomes_one_contained_error_pane() -> None:
    def broken() -> Pane:
        raise RuntimeError("dependency missing")

    panes = build_panes([PlaceholderPane, broken])
    assert len(panes) == 2
    assert isinstance(panes[0], PlaceholderPane)
    assert isinstance(panes[1], UnavailablePane)
    assert "dependency missing" in panes[1].render(80)[0]
    assert panes[1].status() == "unavailable"


def test_lazy_pane_defers_the_import_until_the_container_opens() -> None:
    factory = lazy_pane("lucent.cli.panes.not_a_real_module:Thing")
    # Creating the factory must not import anything.
    pane = build_panes([factory])[0]
    assert isinstance(pane, UnavailablePane)
    assert "not_a_real_module" in pane.render(80)[0] or "No module" in pane.render(80)[0]


def test_lazy_pane_rejects_a_malformed_path() -> None:
    with pytest.raises(ValueError):
        lazy_pane("no-colon-here")


def test_panes_and_commands_do_not_import_prompt_toolkit_for_help() -> None:
    """``lucent-cli --help`` must stay free of terminal libraries."""
    code = (
        "import sys\n"
        "import lucent.cli.panes\n"
        "import lucent.cli.browse\n"
        "import lucent.cli.commands.browse\n"
        "from lucent.cli.main import build_parser\n"
        "build_parser()\n"
        "print('prompt_toolkit' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_browse_is_discovered_as_a_command_module() -> None:
    discovered = {item.name: item for item in command_modules.discover_commands()}
    assert "browse" in discovered
    assert discovered["browse"].conforms


# ---------------------------------------------------------------------------
# Tabs
# ---------------------------------------------------------------------------


def test_tab_cycling_wraps_and_loads_each_pane_on_first_visit() -> None:
    first = FakePane("First")
    second = FakePane("Second")
    third = FakePane("Third")
    state = make_state(first, second, third)

    assert state.active_index == 0
    assert first.loads == 1
    # Selecting the active tab again is a no-op, not a reload.
    state.next_pane(1)
    assert state.active_index == 1
    assert second.loads == 1
    state.next_pane(-1)
    assert state.active_index == 0
    assert first.loads == 1, "revisiting a loaded pane must not reload it"
    state.next_pane(-1)
    assert state.active_index == 2, "previous from the first tab wraps to last"
    assert third.loads == 1
    state.next_pane(1)
    assert state.active_index == 0, "next from the last tab wraps to first"


def test_number_keys_jump_and_out_of_range_is_ignored() -> None:
    state = make_state(FakePane("One"), FakePane("Two"), FakePane("Three"))
    state.jump_to(2)
    assert state.active_index == 1
    state.jump_to(0)
    assert state.active_index == 1
    state.jump_to(9)
    assert state.active_index == 1
    state.jump_to(3)
    assert state.active_index == 2


def test_the_real_application_switches_tabs_with_tab_key() -> None:
    state = drive_keys("\tq", [FakePane("Alpha"), FakePane("Beta")])
    assert state.active_index == 1


def test_the_real_application_jumps_with_a_digit_key() -> None:
    state = drive_keys("3q", [FakePane("A"), FakePane("B"), FakePane("C")])
    assert state.active_index == 2


def test_shift_tab_cycles_backwards() -> None:
    # From the first tab, backwards wraps to the last.
    state = drive_keys("\x1b[Zq", [FakePane("A"), FakePane("B")])
    assert state.active_index == 1


# ---------------------------------------------------------------------------
# Keys and scrolling
# ---------------------------------------------------------------------------


def test_real_key_bindings_scroll_and_reset() -> None:
    # DummyOutput reports 40 rows, so 38 belong to the body. The content must
    # be longer than that for scrolling to have anywhere to go.
    lines = [f"line {number}" for number in range(100)]
    pane = FakePane("Long", lines=lines)
    state = drive_keys("jjq", [pane])
    assert state.scroll == 2

    state = drive_keys("Gq", [pane])
    assert state.scroll == 100 - 38

    state = drive_keys("Ggq", [pane])
    assert state.scroll == 0


def test_help_overlay_toggles_with_question_mark() -> None:
    state = drive_keys("?q", [FakePane("Only")])
    assert state.help_visible is True
    body = "\n".join(state.body_lines())
    assert "Keys" in body
    assert "q / Escape" in body


def test_real_key_bindings_refresh_on_r() -> None:
    pane = FakePane("Only")
    drive_keys("rq", [pane])
    assert pane.loads == 2


def test_escape_and_q_both_exit() -> None:
    for keys in ("q", "\x1b"):
        state = drive_keys(keys, [FakePane("Only")])
        # Reaching this line at all proves the application returned.
        assert state.active_index == 0


# ---------------------------------------------------------------------------
# Input focus and dispatch order
# ---------------------------------------------------------------------------


class ScriptedPane(FakePane):
    """A pane that claims exactly the keys it is told to, recording them all."""

    def __init__(
        self,
        title: str,
        *,
        claims: frozenset[str] = frozenset(),
        capturing: bool = False,
        escape_claims: int = 0,
        lines: list[str] | None = None,
    ) -> None:
        super().__init__(title, lines=lines)
        self.claims = set(claims)
        self.keys: list[str] = []
        self.ticks = 0
        self._capturing = capturing
        self._escape_claims = escape_claims

    @property
    def capturing(self) -> bool:
        return self._capturing

    def handle_key(self, key: str) -> bool:
        self.keys.append(key)
        if key == "escape":
            if self._escape_claims:
                self._escape_claims -= 1
                self._capturing = False
                return True
            return False
        return key in self.claims

    def tick(self) -> bool:
        self.ticks += 1
        return False


class FakeApp:
    """The two application methods a key handler may call."""

    def __init__(self) -> None:
        self.exits = 0
        self.invalidations = 0

    def exit(self) -> None:
        self.exits += 1

    def invalidate(self) -> None:
        self.invalidations += 1


def build_for_focus(
    panes: list[Pane], *, clock: Clock | None = None
) -> tuple[object, browse.BrowseState, Clock]:
    """Build the real application; keys are fired through its one handler."""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    clock = clock or Clock()
    with create_pipe_input() as pipe_input:
        app, state = browse.build_application(
            panes=list(panes),
            input=pipe_input,
            output=DummyOutput(),
            monotonic=clock,
            wall=lambda: FIXED_WALL,
        )
    return app, state, clock


def any_handler(app: object) -> object:
    """The single ``<any>`` binding ``build_application`` installs."""
    bindings = app.key_bindings.bindings  # type: ignore[attr-defined]
    assert len(bindings) == 1, "every key must go through one dispatcher"
    assert bindings[0].keys == ("<any>",), "the flat global binding set is gone"
    return bindings[0].handler


#: Logical key names (the ones ``Pane.handle_key`` documents) to enum names.
SPECIAL_KEYS = {
    "tab": "ControlI",
    "s-tab": "BackTab",
    "escape": "Escape",
    "up": "Up",
    "down": "Down",
    "home": "Home",
    "end": "End",
    "backspace": "ControlH",
    "delete": "Delete",
    "enter": "ControlM",
}


def key_press(name: str, *, special: bool = False) -> object:
    from prompt_toolkit.key_binding import KeyPress
    from prompt_toolkit.keys import Keys

    if special:
        return KeyPress(getattr(Keys, SPECIAL_KEYS[name]), None)
    return KeyPress(name, name)


def fire(app: object, press: object) -> FakeApp:
    from types import SimpleNamespace

    fake_app = FakeApp()
    any_handler(app)(SimpleNamespace(key_sequence=[press], app=fake_app))
    return fake_app


def test_a_pane_that_claims_q_receives_it_and_the_app_does_not_exit() -> None:
    pane = ScriptedPane("Memories", claims=frozenset({"q"}), capturing=True)
    app, _state, _clock = build_for_focus([pane])

    fake_app = fire(app, key_press("q"))

    assert pane.keys == ["q"], "the pane is asked before any global binding"
    assert fake_app.exits == 0, "q belongs to the pane while it is capturing"
    assert fake_app.invalidations == 1


def test_a_pane_that_declines_q_leaves_the_app_exiting_exactly_as_today() -> None:
    pane = ScriptedPane("Plain")
    app, _state, _clock = build_for_focus([pane])

    fake_app = fire(app, key_press("q"))

    assert pane.keys == ["q"], "the pane is still offered the key"
    assert fake_app.exits == 1, "declining falls through to the global q quit"


def test_escape_is_layered_pane_first_app_only_on_decline() -> None:
    pane = ScriptedPane("Memories", escape_claims=1, capturing=True)
    app, _state, _clock = build_for_focus([pane])

    first = fire(app, key_press("escape", special=True))
    assert first.exits == 0, "the pane's own Escape (blur/detail-back) wins"
    assert pane.keys == ["escape"]
    assert pane.capturing is False

    second = fire(app, key_press("escape", special=True))
    assert second.exits == 1, "only an Escape the pane declines leaves the app"


def test_tick_runs_after_a_key_and_before_every_render() -> None:
    pane = ScriptedPane("Timer")
    app, _state, _clock = build_for_focus([pane])
    assert pane.ticks == 0, "construction alone does not tick"

    fire(app, key_press("x"))
    assert pane.ticks == 1, "every handled key advances the pane timer"

    app.before_render.fire()
    assert pane.ticks == 2, "the render loop advances it too"


def test_the_footer_reports_capture_and_never_advertises_q_quit() -> None:
    pane = ScriptedPane("Memories", claims=frozenset({"q"}), capturing=True)
    state = make_state(pane)

    assert state.input_mode == browse.MODE_CAPTURING
    capturing = state.footer_text(200)
    assert "INSERT" in capturing
    assert "q quit" not in capturing, "a user must not believe q quits here"

    pane._capturing = False  # noqa: SLF001 — the pane's own mode switch
    assert state.input_mode == browse.MODE_NAVIGATING
    navigating = state.footer_text(200)
    assert "q quit" in navigating
    assert "INSERT" not in navigating

    # Even when the terminal is too narrow for the hint, no false affordance.
    pane._capturing = True  # noqa: SLF001
    narrow = state.footer_text(40)
    assert "q quit" not in narrow


def test_a_capturing_pane_owns_q_j_digit_and_question() -> None:
    claims = frozenset({"q", "j", "9", "?", "1"})
    pane = ScriptedPane("Memories", claims=claims, capturing=True)
    app, state, _clock = build_for_focus(
        [pane, ScriptedPane("Other", lines=[f"line {n}" for n in range(80)])]
    )

    for key in "qj9?":
        fake_app = fire(app, key_press(key))
        assert fake_app.exits == 0

    assert pane.keys == ["q", "j", "9", "?"]
    assert state.active_index == 0, "a digit was typed, not a jump"
    assert state.scroll == 0, "j was typed, not a scroll"
    assert state.help_visible is False, "? was typed, not the help overlay"


def test_every_global_binding_still_works_when_no_pane_claims_it() -> None:
    """The regression guard: a declining pane restores today's key map."""
    long_lines = [f"line {n}" for n in range(120)]

    def fresh() -> tuple[object, browse.BrowseState, ScriptedPane]:
        pane = ScriptedPane("P", lines=list(long_lines))
        app, state, _clock = build_for_focus(
            [
                pane,
                ScriptedPane("Q", lines=list(long_lines)),
                ScriptedPane("R", lines=list(long_lines)),
            ]
        )
        # The app's render loop normally records this before the first paint.
        state.set_viewport(columns=80, rows=38)
        return app, state, pane

    # Tab cycles forward; Shift-Tab wraps backward.
    app, state, _ = fresh()
    assert fire(app, key_press("tab", special=True)).exits == 0
    assert state.active_index == 1

    app, state, _ = fresh()
    assert fire(app, key_press("s-tab", special=True)).exits == 0
    assert state.active_index == 2, "previous from the first tab wraps to last"

    # 1-9 jump.
    app, state, _ = fresh()
    fire(app, key_press("3"))
    assert state.active_index == 2

    # j / Down scroll down, k / Up scroll back.
    app, state, _ = fresh()
    fire(app, key_press("j"))
    fire(app, key_press("j"))
    fire(app, key_press("down", special=True))
    assert state.scroll == 3
    fire(app, key_press("k"))
    fire(app, key_press("up", special=True))
    assert state.scroll == 1

    # g / Home go to the top, G / End to the bottom.
    app, state, _ = fresh()
    state.scroll_by(10)
    fire(app, key_press("g"))
    assert state.scroll == 0
    state.scroll_by(10)
    fire(app, key_press("home", special=True))
    assert state.scroll == 0
    fire(app, key_press("G"))
    assert state.scroll == 120 - 38
    fire(app, key_press("g"))
    fire(app, key_press("end", special=True))
    assert state.scroll == 120 - 38

    # r refreshes the active pane.
    app, state, pane = fresh()
    fire(app, key_press("r"))
    assert pane.loads == 2

    # ? toggles the help overlay.
    app, state, _ = fresh()
    fire(app, key_press("?"))
    assert state.help_visible is True

    # q and Escape still quit.
    app, _state, _ = fresh()
    assert fire(app, key_press("q")).exits == 1
    app, _state, _ = fresh()
    assert fire(app, key_press("escape", special=True)).exits == 1


def test_the_debounce_fires_exactly_one_request_from_the_container_loop() -> None:
    """Two fast keystrokes, one request — the same clock the pane was given."""
    from lucent.cli.panes.memories import DEBOUNCE_SECONDS, MAX_LIMIT, MemoriesPane

    class SearchClient:
        def __init__(self) -> None:
            self.calls = 0
            self.params: dict[str, object] = {}

        def get(self, path: str, params: dict[str, object] | None = None) -> dict[str, object]:
            self.calls += 1
            self.params = dict(params or {})
            return {
                "memories": [],
                "total_count": 0,
                "offset": 0,
                "limit": MAX_LIMIT,
                "has_more": False,
            }

    clock = Clock()
    client = SearchClient()
    pane = MemoriesPane(client=client, monotonic=clock)
    app, state, _clock = build_for_focus([pane], clock=clock)
    baseline = client.calls  # the initial load

    assert fire(app, key_press("/")).exits == 0
    assert fire(app, key_press("q")).exits == 0
    assert client.calls == baseline, "a keystroke is not a request"

    clock.advance(DEBOUNCE_SECONDS + 0.01)
    assert state.tick() is True
    assert client.calls == baseline + 1, "the burst produced one request"
    assert client.params.get("query") == "q", "q was typed into the query"
    assert state.tick() is False, "the request is not repeated"


# ---------------------------------------------------------------------------
# Error containment
# ---------------------------------------------------------------------------


def test_a_pane_whose_load_raises_renders_inline_and_keeps_running() -> None:
    broken = FakePane("Broken", load_error="connection refused")
    state = make_state(broken)
    body = "\n".join(state.body_lines())
    assert "Broken could not load" in body
    assert "connection refused" in body
    assert state.footer_text(120).startswith("error")

    # The container is still fully usable: switching tabs and drawing work.
    other = FakePane("Other")
    state = make_state(broken, other)
    state.next_pane(1)
    assert "Other body" in "\n".join(state.body_lines())
    assert state.footer_text(120).startswith("ready")


def test_a_pane_whose_render_raises_is_contained_too() -> None:
    broken = FakePane("Broken", render_error="bad template")
    state = make_state(broken)
    body = "\n".join(state.body_lines())
    assert "Broken could not render" in body
    assert "bad template" in body


def test_the_real_application_stays_up_when_load_fails() -> None:
    state = drive_keys("q", [FakePane("Broken", load_error="nope")])
    assert "could not load" in "\n".join(state.body_lines())


# ---------------------------------------------------------------------------
# Refresh gating
# ---------------------------------------------------------------------------


def test_auto_refresh_only_the_active_pane_and_only_when_due() -> None:
    clock = Clock(100.0)
    first = FakePane("First", refresh_seconds=5.0)
    second = FakePane("Second", refresh_seconds=1.0)
    state = make_state(first, second, clock=clock)
    assert first.loads == 1

    # Not yet due.
    assert state.maybe_auto_refresh() is False
    assert first.loads == 1

    clock.advance(5.0)
    assert state.maybe_auto_refresh() is True
    assert first.loads == 2
    # The inactive pane is never polled, however overdue it would be.
    assert second.loads == 0

    # Switching starts the newly active pane, not the old one.
    state.next_pane(1)
    assert second.loads == 1
    assert first.loads == 2


def test_manual_refresh_is_never_automatic() -> None:
    clock = Clock(100.0)
    manual = FakePane("Manual", refresh_seconds=None)
    state = make_state(manual, clock=clock)
    clock.advance(10_000)
    assert state.maybe_auto_refresh() is False
    assert manual.loads == 1


def test_the_application_polls_before_each_render() -> None:
    """The loop wiring, not just the state: before_render drives the refresh."""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    clock = Clock(100.0)
    pane = FakePane("Auto", refresh_seconds=5.0)
    with create_pipe_input() as pipe_input:
        app, _state = browse.build_application(
            panes=[pane],
            input=pipe_input,
            output=DummyOutput(),
            monotonic=clock,
            wall=lambda: FIXED_WALL,
        )
    assert pane.loads == 1
    clock.advance(5.0)
    app.before_render.fire()
    assert pane.loads == 2


# ---------------------------------------------------------------------------
# Width degradation
# ---------------------------------------------------------------------------


def test_narrow_tab_bar_is_plain_text_with_bracketed_active_tab() -> None:
    state = make_state(FakePane("Activity"), FakePane("Sessions"))
    text = state.tab_text(59)
    assert "[Activity]" in text
    assert "[" not in text.replace("[Activity]", "")
    for box in ("─", "│", "┌", "└", "├"):
        assert box not in text
    # Wide rendering uses reverse video instead of the bracket marker.
    wide = state.tab_fragments(80)
    assert ("class:tab-active", " Activity ") in wide
    assert "[Activity]" not in state.tab_text(80)


def test_narrow_clipping_never_cuts_mid_word() -> None:
    state = make_state(FakePane("Activity Monitor"))
    text = state.tab_text(10)
    assert text == "[Activity"
    assert "Monit" not in text


def test_footer_carries_status_time_and_hints() -> None:
    state = make_state(FakePane("Only", status="2 rows"))
    footer = state.footer_text(200)
    assert footer.startswith("2 rows · updated " + FIXED_STAMP)
    assert "Tab" in footer and "q quit" in footer
    narrow = state.footer_text(59)
    assert FIXED_STAMP in narrow
    assert len(narrow) <= 59


class LeveledPane(FakePane):
    """A pane whose own status names the level its consume-the-key view is on."""

    def __init__(self) -> None:
        super().__init__("Requests", lines=["list body"])
        self.level = "list"

    def status(self) -> str:
        return f"{self.level} · 1 of 1"

    def handle_key(self, key: str) -> bool:
        if key in ("enter", "return"):
            self.level = "detail"
            self.lines = ["detail body"]
            return True
        return False


def test_the_footer_follows_a_pane_into_its_detail_view_without_a_refresh() -> None:
    """Entering a second level is a pane-owned key; the footer must keep up."""
    pane = LeveledPane()
    app, state, _clock = build_for_focus([pane])
    assert "list · 1 of 1" in state.footer_text(200)

    fire(app, key_press("enter", special=True))

    assert pane.loads == 1, "entering the detail must not require an r refresh"
    footer = state.footer_text(200)
    assert "detail · 1 of 1" in footer, footer
    assert "list ·" not in footer


def test_a_container_level_error_still_outranks_a_pane_status() -> None:
    """The live re-read must not paper over a pane whose load failed."""
    state = make_state(FakePane("Broken", load_error="connection refused"))
    assert state.footer_text(200).startswith("error")


def test_body_lines_are_clipped_to_the_terminal_width() -> None:
    pane = FakePane("Only", lines=["x" * 100])
    state = make_state(pane)
    state.set_viewport(columns=40, rows=5)
    body = state.body_lines()
    assert body and len(body[0]) <= 40


# ---------------------------------------------------------------------------
# Scroll retention across repaints
# ---------------------------------------------------------------------------


def test_a_repaint_keeps_scroll_unless_the_content_height_changes() -> None:
    pane = FakePane("Long", lines=[f"line {n}" for n in range(30)])
    state = make_state(pane)
    state.set_viewport(columns=80, rows=10)
    state.scroll_bottom()
    assert state.scroll == 20

    # Same height: a refresh must not jump back to the top.
    state.refresh()
    state.body_lines()
    assert state.scroll == 20

    # Shorter content: the offset is clamped only as far as it must be.
    pane.lines = [f"line {n}" for n in range(12)]
    state.body_lines()
    assert state.scroll == 2


# ---------------------------------------------------------------------------
# Refusal without a terminal
# ---------------------------------------------------------------------------


def test_command_refuses_a_pipe_and_says_why(capsys: pytest.CaptureFixture[str]) -> None:
    code = browse_command.run(argparse.Namespace(), CliConfig())
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == "", "a refused run must write nothing to stdout"
    assert "interactive terminal" in captured.err
    assert "is not a terminal" in captured.err
    assert "\x1b" not in captured.out + captured.err


def test_command_refuses_json_with_a_named_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = browse_command.run(argparse.Namespace(), CliConfig(output="json"))
    captured = capsys.readouterr()
    assert code == 2
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_a_terminal"
    assert "--json" in payload["error"]["message"]
    assert "\x1b" not in captured.out


def test_run_browse_refuses_before_writing_anything() -> None:
    out = io.StringIO()
    err = io.StringIO()
    code = browse.run_browse(stdin=io.StringIO(), stdout=out, stderr=err)
    assert code == 2
    assert out.getvalue() == ""
    assert "interactive terminal" in err.getvalue()
    assert browse.terminal_problem(io.StringIO(), io.StringIO()) == ("stdin is not a terminal")


# ---------------------------------------------------------------------------
# REPL entry point
# ---------------------------------------------------------------------------


class SilentApi:
    """A transport double: the slash-command tests never start a turn."""

    def submit_turn(self, **kwargs: object):
        return iter(())

    def cancel_turn(self, turn_id: str) -> None:
        pass


def make_repl(lines: list[str]):
    from lucent.cli.render import Renderer
    from lucent.cli.repl import Repl

    out = io.StringIO()
    err = io.StringIO()
    repl = Repl(
        api=SilentApi(),
        session_id="sess-1",
        renderer=Renderer(out, color=False, width=0, interactive=False),
        out=out,
        err=err,
        input_fn=lambda: lines.pop(0) if lines else (_ for _ in ()).throw(EOFError()),
        interactive=False,
        enable_history=False,
    )
    return repl, out, err


def test_browse_is_one_row_in_the_command_table() -> None:
    from lucent.cli.repl import COMMAND_TABLE, help_text

    rows = [command for command in COMMAND_TABLE if command.name == "/browse"]
    assert len(rows) == 1, "the REPL entry point must be exactly one row"
    assert rows[0].usage == "/browse"
    assert rows[0].summary
    assert "/browse" in help_text()


def test_slash_browse_on_a_pipe_refuses_instead_of_taking_the_screen() -> None:
    repl, out, _ = make_repl(["/browse", "/quit"])
    assert repl.run() == 0
    text = out.getvalue()
    assert "/browse needs an interactive terminal" in text
    assert "Unknown command" not in text
    assert "\x1b" not in text


def test_slash_browse_opens_the_inline_switcher_when_a_prompt_exists() -> None:
    """``/browse`` is the inline switcher now; ``lucent-cli browse`` is the
    full-screen container."""

    class InlineSession:
        def __init__(self) -> None:
            self.opened = 0

        def open_sections(self) -> int:
            self.opened += 1
            return 0

    repl, out, _ = make_repl(["/quit"])
    # A real prompt session is what makes the terminal available; the test
    # supplies a double carrying the inline switcher instead of building one.
    session = InlineSession()
    repl._input_session = session
    repl._slash_command("/browse")
    assert session.opened == 1
    assert "Unknown command" not in out.getvalue()
