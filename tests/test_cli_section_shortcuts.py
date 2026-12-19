"""Unit tests for the direct section jumps: Alt-1..Alt-5.

Ctrl-S opens a chooser, then a second gesture picks a section. These tests pin
the shortcut that removes the chooser for the five known sections:

* each Alt chord is bound to an *escape-prefixed digit*, never to a bare
  digit, so typing a message is untouched;
* the chord fires whatever the buffer holds — a modifier chord cannot be part
  of typed text — and exits with a NUL-framed sentinel no typed line can mean;
* a jump lands in the same :class:`InlineSections` view a pick creates, in
  registry order, replacing a section that is already shown;
* the shortcut is discoverable: the chrome hint names it and every chooser row
  labels its own key.

The real-terminal proof — that the bytes ``ESC 2`` reach the binding through a
pty and the section opens over preserved scrollback — lives in
``test_cli_inline_sections_pty.py``.
"""

from __future__ import annotations

from typing import Any

from prompt_toolkit.keys import Keys

from lucent.cli.prompt import (
    COMPACT_SECTION_HINT,
    SECTION_HINT,
    SECTION_JUMP_PREFIX,
    SECTION_KEY,
    SECTION_REQUEST,
    SECTION_SHORTCUTS,
    ChromeCounts,
    InlineSections,
    InteractiveSession,
    PromptState,
    SectionChooser,
    Status,
    build_key_bindings,
    build_sections_application,
    chrome_lines,
    run_sections,
    section_jump_index,
    section_jump_request,
    toolbar_text,
)
from tests.test_cli_inline_sections import _entries, _panes

TITLES = ["Activity", "Requests", "Memories", "Handoffs", "Definitions"]


# ---------------------------------------------------------------------------
# Bindings: a chord per section, no stolen key
# ---------------------------------------------------------------------------


def test_alt_digits_are_bound_and_no_bare_digit_is_stolen() -> None:
    keys = {binding.keys for binding in build_key_bindings().bindings}

    for number in range(1, SECTION_SHORTCUTS + 1):
        assert (Keys.Escape, str(number)) in keys, f"Alt-{number} opens a section"
        assert (str(number),) not in keys, "a bare digit must stay a typed character"

    # Ctrl-S still opens the chooser; Tab still belongs to completion.
    assert (Keys.ControlS,) in keys
    assert (Keys.ControlI,) not in keys
    assert SECTION_KEY == "c-s"


def test_every_shortcut_binding_exits_with_its_own_section_request() -> None:
    """Driving the real prompt pipeline proves both the chord and its result."""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    for number in range(1, SECTION_SHORTCUTS + 1):
        with create_pipe_input() as pipe_input:
            session = PromptSession(
                key_bindings=build_key_bindings(),
                input=pipe_input,
                output=DummyOutput(),
                complete_while_typing=False,
            )
            # A non-empty buffer is the interesting case: a shortcut must not
            # depend on the prompt being empty, because it cannot be text.
            pipe_input.send_text("half a message")
            pipe_input.send_text(f"\x1b{number}")
            result = session.prompt("lucent> ")

        assert section_jump_index(result) == number - 1


def test_jump_sentinels_round_trip_and_reject_typed_lines() -> None:
    assert section_jump_index(section_jump_request(0)) == 0
    assert section_jump_index(section_jump_request(4)) == 4
    assert section_jump_request(4) == f"{SECTION_JUMP_PREFIX}4\x00"

    for ordinary in ("", "hello", "/help", SECTION_REQUEST, "1", "⌥1"):
        assert section_jump_index(ordinary) is None
    assert section_jump_index(f"{SECTION_JUMP_PREFIX}x\x00") is None
    assert section_jump_index(f"{SECTION_JUMP_PREFIX}1") is None


# ---------------------------------------------------------------------------
# The jump path: same view as a pick, deterministic replacement
# ---------------------------------------------------------------------------


def test_each_shortcut_opens_the_section_at_its_registry_position() -> None:
    entries = _entries()
    assert [entry.title for entry in entries] == TITLES

    for index, title in enumerate(TITLES):
        viewer = InlineSections(entries, start=index)
        # The chooser is skipped entirely: this is the section, not a list.
        assert viewer.mode == "section"
        assert viewer.entry is not None
        assert viewer.entry.title == title
        assert viewer.footer(200) != "up/down choose · Enter open · Esc cancel"


def test_a_jump_replaces_a_section_that_is_already_open() -> None:
    viewer = InlineSections(_entries(), start=0)
    assert viewer.entry is not None and viewer.entry.title == "Activity"

    opened = viewer.open_at(2)

    assert opened is not None
    assert opened.title == "Memories"
    assert viewer.mode == "section"
    assert viewer.entry is not None and viewer.entry.title == "Memories"


def test_an_out_of_range_shortcut_falls_back_to_the_chooser() -> None:
    viewer = InlineSections(_entries(), start=SECTION_SHORTCUTS)
    assert viewer.mode == "choosing"
    assert viewer.open_at(99) is None
    assert viewer.mode == "choosing"


def test_the_application_opens_the_named_section_without_a_chooser() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    viewer = InlineSections(_entries(), start=1)  # Requests
    with create_pipe_input() as pipe_input:
        app = build_sections_application(viewer, input=pipe_input, output=DummyOutput())
        pipe_input.send_text("q")
        app.run()

    assert viewer.entry is not None
    assert viewer.entry.title == "Requests"


def test_run_sections_accepts_a_start_section_and_closes_normally() -> None:
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe_input:
        pipe_input.send_text("q")
        code = run_sections(
            panes=_panes(),
            start=3,  # Handoffs
            input=pipe_input,
            output=DummyOutput(),
        )
    assert code == 0


# ---------------------------------------------------------------------------
# Prompt wiring: read() routes the sentinel to the jump
# ---------------------------------------------------------------------------


class FakePromptSession:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.input = object()
        self.output = object()
        self.messages: list[Any] = []

    def prompt(self, message: Any = "") -> str:
        self.messages.append(message)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


def test_read_opens_the_named_section_then_returns_the_next_line() -> None:
    session = FakePromptSession([section_jump_request(2), "hello"])
    interactive = InteractiveSession(session, status=Status(), history_path=None)
    opened: list[int | None] = []
    interactive.open_sections = (  # type: ignore[method-assign]
        lambda index=None: opened.append(index) or 0
    )

    assert interactive.read(PromptState(prompt="lucent> ")) == "hello"
    assert opened == [2], "the jump index, not the chooser, reaches run_sections"
    assert len(session.messages) == 2, "the prompt is opened again after the section"


# ---------------------------------------------------------------------------
# Discoverability: the shortcut cannot exist invisibly
# ---------------------------------------------------------------------------


def test_the_chrome_hint_names_the_shortcuts() -> None:
    assert "⌥1-5" in SECTION_HINT
    assert "⌥1-5" in COMPACT_SECTION_HINT

    status = Status(
        agent="lucent-dev",
        model="a-model",
        state_line=True,
        counts=ChromeCounts(running=1),
    )
    full = "\n".join(chrome_lines(status, width=200))
    assert SECTION_HINT in full
    assert "⌥1-5 jump" in full, full

    # The narrow form keeps the shortcut even when the long hint is dropped.
    compact = toolbar_text(status, width=200, section_hint=COMPACT_SECTION_HINT)
    assert "⌥1-5" in compact


def test_every_chooser_row_labels_its_shortcut() -> None:
    chooser = SectionChooser(_entries())
    lines = chooser.render(width=200)
    body = "\n".join(lines)

    for index, title in enumerate(TITLES, start=1):
        row = next(line for line in lines if title in line)
        assert f"⌥{index}" in row, (title, row)

    assert "Sections" in body


def test_a_section_past_the_shortcut_count_has_no_label() -> None:
    from lucent.cli.prompt import SectionEntry

    entries = _entries() + (SectionEntry(key="sixth", title="Sixth", pane=object()),)
    lines = SectionChooser(entries).render(width=200)
    row = next(line for line in lines if "Sixth" in line)
    assert "⌥" not in row
