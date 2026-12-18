"""The ``lucent-cli browse`` container: a full-screen tabbed viewer.

This module is the only place in the CLI that owns an alternate screen. It
builds a ``prompt_toolkit`` application whose layout is three rows of
responsibility:

* a tab bar naming every pane, with the active one in reverse video;
* the active pane's body, scrollable;
* a footer with the pane's own status, when it was last updated, and the keys.

The application is deliberately thin: :class:`BrowseState` is ordinary Python,
holds every decision (which tab, scroll offset, refresh timing, error
containment), and is fully testable with a fake clock and fake panes. The
builder only wires that state to prompt_toolkit controls and key bindings.

Two constraints shape the imports:

* **prompt_toolkit is imported inside the builder.** This package ships in the
  server image through the Dockerfile's ``lucent*`` glob, and ``lucent-cli``
  imports every command module to build ``--help``. A module-scope import here
  would put a terminal library into both paths for no reason.
* **A terminal is required.** :func:`run_browse` refuses before importing
  prompt_toolkit when stdin or stdout is not a TTY, and the command layer
  refuses ``--json`` for the same reason. A refused run writes nothing to
  stdout, which is what keeps a redirected stream free of escape bytes.

A pane's ``load()`` (or ``render()``) raising is an inline error line, never an
exit: a viewer that dies because one section is unavailable is not a viewer.

Input focus
-----------
The container is in one of two modes, and the active pane decides which:

``NAVIGATING``
    No pane is taking text. Every global binding — Tab cycling, 1-9 jumps,
    j/k scrolling, r, ?, q, Escape — behaves exactly as it always did.
``CAPTURING``
    The pane is taking text (a search query, for instance). Every key is
    offered to the pane first and the container acts on it only if the pane
    declines, so ``q``, ``j`` and digits become characters instead of
    quitting, scrolling or jumping.

A pane opts into ``CAPTURING`` by exposing a ``capturing`` attribute or
no-argument method that returns true while it owns the keyboard. A pane that
says nothing is navigating, which is what keeps panes that never take input
unchanged: declining is the default. Escape is layered by the same dispatch —
the pane may blur a query or step back from a detail view, and only an
Escape the pane declines exits the application.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Sequence
from typing import Any, TextIO

from lucent.cli.panes import Pane, build_panes

#: Below this many columns the tab bar and footer drop styling and the active
#: tab is marked with square brackets instead of reverse video.
NARROW_WIDTH = 60

#: Auto-refresh poll interval for the application loop. Each pane still
#: refreshes only when its own ``refresh_seconds`` has elapsed.
REFRESH_POLL_SECONDS = 1.0

#: The footer's key affordance, longest form first so a narrower terminal can
#: fall back to :data:`COMPACT_HINTS` rather than clipping a hint mid-word.
KEY_HINTS = "Tab cycle · 1-9 jump · j/k scroll · g/G top/bottom · r refresh · ? help · q quit"
COMPACT_HINTS = "Tab 1-9 j/k g/G r ? q"

#: The footer while the active pane owns the keyboard. It must never advertise
#: ``q quit`` in this mode: ``q`` is a character in the pane's own input.
CAPTURE_HINTS = "INSERT — Esc to navigate · keys go to the active pane"
COMPACT_CAPTURE_HINTS = "INSERT — Esc to navigate"

#: The two input modes. The word is part of the footer contract, not styling.
MODE_NAVIGATING = "navigating"
MODE_CAPTURING = "capturing"

#: The ``?`` overlay. Plain text rows, no box drawing.
HELP_LINES: tuple[str, ...] = (
    "",
    "  Keys",
    "",
    "  Tab / Shift-Tab   next / previous pane",
    "  1-9               jump to a pane",
    "  j / Down          scroll down",
    "  k / Up            scroll up",
    "  g / Home          top",
    "  G / End           bottom",
    "  r                 refresh the active pane now",
    "  ?                 close this help",
    "  q / Escape        exit",
    "",
)

#: Marker the narrow tab bar puts around the active pane's title.
NARROW_ACTIVE = "[{title}]"


def clip_text(text: str, width: int) -> str:
    """Fit *text* into *width* columns without cutting a word in half.

    A hard cut is used only when the line has no space to break at, because
    dropping a whole line is worse than one clipped word and a half-word tab
    label reads as a rendering bug.
    """
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    cut = text[:width]
    if text[width] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip()


def _reason(exc: BaseException) -> str:
    """One short, single-line reason from an exception."""
    text = " ".join(str(exc).split())
    if not text:
        return type(exc).__name__
    return text if len(text) <= 120 else text[:119] + "…"


def _pane_capturing(pane: Pane) -> bool:
    """Whether *pane* is taking text input right now.

    A pane opts in by exposing ``capturing`` — a boolean attribute or a
    no-argument callable. Silence means "navigating": the container never
    infers capture from what a key did, because a pane's own command keys
    (``t`` to filter, say) are indistinguishable from typed text from here.
    """
    declared = getattr(pane, "capturing", False)
    if callable(declared):
        try:
            declared = declared()
        except Exception:  # noqa: BLE001 — a broken accessor is not a mode change
            return False
    return bool(declared)


def _pane_status(pane: Pane) -> str:
    """The pane's own footer line, single-spaced; never raises."""
    try:
        return " ".join(str(pane.status()).split())
    except Exception as exc:  # noqa: BLE001 — a status line is optional
        return f"status unavailable: {_reason(exc)}"


def _is_tty(stream: TextIO | None) -> bool:
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, ValueError):
        return False


def terminal_problem(stdin: TextIO | None = None, stdout: TextIO | None = None) -> str | None:
    """Why this process cannot host the container, or ``None`` when it can."""
    source = sys.stdin if stdin is None else stdin
    target = sys.stdout if stdout is None else stdout
    if not _is_tty(source):
        return "stdin is not a terminal"
    if not _is_tty(target):
        return "stdout is not a terminal"
    return None


class _Slot:
    """One pane plus the container-owned state around it."""

    __slots__ = (
        "pane",
        "lines",
        "height",
        "scroll",
        "status",
        "load_error",
        "render_error",
        "updated_at",
        "fetched_at",
        "loaded_once",
    )

    def __init__(self, pane: Pane) -> None:
        self.pane = pane
        self.lines: list[str] = []
        self.height: int | None = None
        self.scroll = 0
        self.status = ""
        self.load_error: str | None = None
        self.render_error: str | None = None
        self.updated_at: float | None = None
        self.fetched_at: float | None = None
        self.loaded_once = False


class BrowseState:
    """Everything the container decides, independent of prompt_toolkit.

    ``monotonic`` gates auto-refresh (a fake clock makes the interval test
    deterministic); ``wall`` stamps the footer's ``HH:MM:SS``.
    """

    def __init__(
        self,
        panes: Sequence[Pane],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if not panes:
            raise ValueError("the browse container needs at least one pane")
        self._slots = [_Slot(pane) for pane in panes]
        self.active_index = 0
        self.help_visible = False
        self.width = 80
        self.viewport_height = 20
        self._monotonic = monotonic
        self._wall = wall
        # The first tab has something to show before the first key press.
        self.refresh()

    # -- active pane -------------------------------------------------------

    @property
    def active_slot(self) -> _Slot:
        return self._slots[self.active_index]

    @property
    def panes(self) -> tuple[Pane, ...]:
        return tuple(slot.pane for slot in self._slots)

    @property
    def capturing(self) -> bool:
        """Whether the active pane owns the keyboard (see the module docstring)."""
        return _pane_capturing(self.active_slot.pane)

    @property
    def input_mode(self) -> str:
        """``"capturing"`` or ``"navigating"``, for the footer and for tests."""
        return MODE_CAPTURING if self.capturing else MODE_NAVIGATING

    # -- input -------------------------------------------------------------

    def dispatch_key(self, key: str) -> bool:
        """Route one key; return whether the application should exit.

        The active pane sees the key first. A true return from its
        ``handle_key`` consumes the key, so the container's own bindings never
        run — that is what lets a query line own ``q``, ``j`` or a digit. A
        pane that returns false, raises, or has no ``handle_key`` at all
        declines, and every global binding behaves exactly as before.

        Escape is layered by the same rule: a pane may blur a query or step
        back from a detail view, and only an Escape the pane declines exits.
        """
        slot = self.active_slot
        handler = getattr(slot.pane, "handle_key", None)
        if callable(handler):
            try:
                if handler(key):
                    return False
            except Exception as exc:  # noqa: BLE001 — a pane never ends the app
                slot.status = f"key error: {_reason(exc)}"
                return False
        return self._global_key(key)

    def _global_key(self, key: str) -> bool:
        """The container's own bindings; return whether the app should exit."""
        if key == "tab":
            self.next_pane(1)
        elif key == "s-tab":
            self.next_pane(-1)
        elif key in ("j", "down"):
            self.scroll_by(1)
        elif key in ("k", "up"):
            self.scroll_by(-1)
        elif key in ("g", "home"):
            self.scroll_top()
        elif key in ("G", "end"):
            self.scroll_bottom()
        elif key == "r":
            self.refresh()
        elif key == "?":
            self.toggle_help()
        elif key in ("q", "escape"):
            return True
        elif len(key) == 1 and key in "123456789":
            self.jump_to(int(key))
        return False

    def tick(self) -> bool:
        """Advance the active pane's timer; return whether it did some work.

        Debounced work (a search that waits for the query to go quiet) lives
        in the pane; the container only guarantees the clock is asked often
        enough — after every key and before every render.
        """
        timer = getattr(self.active_slot.pane, "tick", None)
        if not callable(timer):
            return False
        try:
            return bool(timer())
        except Exception as exc:  # noqa: BLE001 — a pane never ends the app
            self.active_slot.status = f"timer error: {_reason(exc)}"
            return False

    @property
    def scroll(self) -> int:
        return self.active_slot.scroll

    @property
    def loaded_lines(self) -> list[str]:
        return list(self.active_slot.lines)

    def select(self, index: int) -> bool:
        """Make the pane at *index* active; return whether it changed."""
        if not 0 <= index < len(self._slots):
            return False
        if index == self.active_index:
            return False
        self.active_index = index
        if not self.active_slot.loaded_once:
            self.refresh()
        return True

    def next_pane(self, step: int = 1) -> None:
        """Cycle by *step* panes, wrapping at either end."""
        count = len(self._slots)
        self.select((self.active_index + step) % count)

    def jump_to(self, number: int) -> None:
        """Jump to the 1-based pane number, ignoring an out-of-range digit."""
        if 1 <= number <= len(self._slots):
            self.select(number - 1)

    # -- loading -----------------------------------------------------------

    def refresh(self) -> bool:
        """Reload the active pane; return whether its data was fetched.

        A pane whose ``load()`` raises keeps its error as an inline line and
        the container stays usable. The failure is retried by the next
        refresh, so a transient outage is not sticky.
        """
        slot = self.active_slot
        slot.loaded_once = True
        slot.load_error = None
        slot.render_error = None
        try:
            slot.pane.load()
        except Exception as exc:  # noqa: BLE001 — a pane never ends the app
            slot.load_error = _reason(exc)
            slot.status = "error"
            slot.updated_at = self._wall()
            slot.fetched_at = self._monotonic()
            return False
        # ``_pane_status`` never raises, so the timestamps are unconditional:
        # a pane whose status accessor is broken still counts as refreshed.
        slot.status = _pane_status(slot.pane)
        slot.updated_at = self._wall()
        slot.fetched_at = self._monotonic()
        return True

    def maybe_auto_refresh(self, now: float | None = None) -> bool:
        """Refresh the active pane when its own interval has elapsed.

        Only the active pane is ever polled: inactive tabs cost nothing while
        they are not on screen. ``None`` means manual refresh only.
        """
        slot = self.active_slot
        interval = slot.pane.refresh_seconds
        if interval is None:
            return False
        moment = self._monotonic() if now is None else now
        if slot.loaded_once and slot.fetched_at is not None:
            if moment - slot.fetched_at < interval:
                return False
        return self.refresh()

    # -- rendering ---------------------------------------------------------

    def set_viewport(self, *, columns: int, rows: int) -> None:
        """Record the terminal's drawable size, clamping only if it shrank."""
        self.width = max(20, int(columns))
        self.viewport_height = max(1, int(rows))
        slot = self.active_slot
        if slot.height is not None:
            slot.scroll = min(slot.scroll, self._max_scroll(slot))

    def tab_text(self, width: int | None = None) -> str:
        """The tab bar as plain text, used by tests and narrow rendering."""
        return "".join(text for _, text in self.tab_fragments(width))

    def tab_fragments(self, width: int | None = None) -> list[tuple[str, str]]:
        """The tab bar as prompt_toolkit fragments.

        Below :data:`NARROW_WIDTH` the line is plain text with the active tab
        in square brackets. Above it, each title is a padded label and the
        active label carries ``class:tab-active`` (reverse video). A tab that
        does not fit is omitted whole rather than sliced.
        """
        columns = self.width if width is None else max(0, int(width))
        titles = [slot.pane.title for slot in self._slots]
        if columns < NARROW_WIDTH:
            parts = [
                NARROW_ACTIVE.format(title=title) if index == self.active_index else title
                for index, title in enumerate(titles)
            ]
            return [("", clip_text(" ".join(parts), columns))]

        fragments: list[tuple[str, str]] = []
        used = 0
        for index, title in enumerate(titles):
            label = f" {title} "
            addition = len(label) + (2 if fragments else 0)
            if used + addition > columns:
                break
            if fragments:
                fragments.append(("", "  "))
            style = "class:tab-active" if index == self.active_index else ""
            fragments.append((style, label))
            used += addition
        if not fragments:
            return [("", clip_text(" ".join(titles), columns))]
        return fragments

    def _max_scroll(self, slot: _Slot) -> int:
        height = slot.height or 0
        return max(0, height - self.viewport_height)

    def _render_slot(self, slot: _Slot) -> list[str]:
        """Draw a pane's body, containing a render failure as one line."""
        if slot.load_error is not None:
            lines = [f"{slot.pane.title} could not load: {slot.load_error}"]
        else:
            try:
                lines = [str(line) for line in slot.pane.render(self.width)]
            except Exception as exc:  # noqa: BLE001 — a pane never ends the app
                slot.render_error = _reason(exc)
                lines = [f"{slot.pane.title} could not render: {slot.render_error}"]
        # A height change is the one thing allowed to move the scroll offset:
        # it must never jump back to the top on an ordinary repaint.
        if slot.height != len(lines):
            slot.height = len(lines)
            slot.scroll = min(slot.scroll, self._max_scroll(slot))
        slot.lines = lines
        return lines

    def body_lines(self) -> list[str]:
        """The viewport's visible body lines, already clipped to width."""
        if self.help_visible:
            return [clip_text(line, self.width) for line in HELP_LINES[: self.viewport_height]]
        slot = self.active_slot
        lines = self._render_slot(slot)
        start = min(slot.scroll, self._max_scroll(slot))
        visible = lines[start : start + self.viewport_height]
        return [clip_text(line, self.width) for line in visible]

    def _live_status(self) -> str:
        """Re-read the active pane's own status for the footer.

        ``refresh()`` is not the only thing that moves a pane's status: a
        detail or result view is entered by a key the pane consumes, and the
        pane's own timer can change it too. Reading the pane at render time
        keeps the footer true — no ``r`` needed to learn where you are, in
        every pane, not just the one that reported the staleness.
        """
        slot = self.active_slot
        if slot.load_error is not None:
            # The container's own word for data that never arrived outranks
            # whatever the pane would say about it.
            return "error"
        text = _pane_status(slot.pane)
        if text:
            slot.status = text
        return slot.status or "ready"

    def footer_text(self, width: int | None = None) -> str:
        """Pane status, last update time, then the key hints that fit."""
        columns = self.width if width is None else max(0, int(width))
        slot = self.active_slot
        status = self._live_status()
        stamp = (
            time.strftime("%H:%M:%S", time.localtime(slot.updated_at))
            if slot.updated_at is not None
            else "--:--:--"
        )
        facts = f"{status} · updated {stamp}"
        if self.capturing:
            # Never advertise "q quit" while a pane owns the keyboard: ``q``
            # is a character there, and a hint that lies is worse than none.
            hints_options = (CAPTURE_HINTS, COMPACT_CAPTURE_HINTS, "")
        else:
            hints_options = (KEY_HINTS, COMPACT_HINTS, "")
        for hints in hints_options:
            line = facts if not hints else f"{facts} · {hints}"
            if len(line) <= columns:
                return line
        return clip_text(facts, columns)

    # -- scrolling ---------------------------------------------------------

    def scroll_by(self, delta: int) -> None:
        slot = self.active_slot
        self._render_slot(slot)
        slot.scroll = max(0, min(self._max_scroll(slot), slot.scroll + delta))

    def scroll_top(self) -> None:
        self.active_slot.scroll = 0

    def scroll_bottom(self) -> None:
        slot = self.active_slot
        self._render_slot(slot)
        slot.scroll = self._max_scroll(slot)

    # -- overlays ----------------------------------------------------------

    def toggle_help(self) -> None:
        self.help_visible = not self.help_visible


def build_application(
    *,
    panes: Sequence[Pane] | None = None,
    state: BrowseState | None = None,
    config: Any = None,
    input: Any = None,
    output: Any = None,
    monotonic: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> tuple[Any, BrowseState]:
    """Build the full-screen application and the state behind it.

    ``config`` is the resolved :class:`~lucent.cli.config.CliConfig` the
    command line produced. It reaches every pane through
    :func:`~lucent.cli.panes.build_panes`, so ``--host`` and ``--profile``
    select the server the panes read instead of being dropped at the door.

    ``prompt_toolkit`` is imported here, not at module scope. Returning the
    state alongside the application keeps the key bindings and the tests
    looking at the same decisions.
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Dimension, HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    if state is None:
        state = BrowseState(
            build_panes(config=config) if panes is None else panes,
            monotonic=monotonic,
            wall=wall,
        )

    style = Style.from_dict(
        {
            "tab": "",
            "tab-active": "reverse",
            "footer": "reverse",
        }
    )

    from prompt_toolkit.keys import Keys

    #: Prompt_toolkit key names the pane contract speaks, mapped to the
    #: logical names ``handle_key`` documents. A printable key is its own
    #: one-character name; everything else keeps its enum value (which is the
    #: binding name, e.g. ``"up"``) when it is not listed here.
    key_names = {
        Keys.Escape: "escape",
        Keys.ControlI: "tab",
        Keys.BackTab: "s-tab",
        Keys.Up: "up",
        Keys.Down: "down",
        Keys.Home: "home",
        Keys.End: "end",
        Keys.ControlH: "backspace",
        Keys.Delete: "delete",
        Keys.ControlM: "enter",
    }

    def _key_name(event: Any) -> str:
        press = event.key_sequence[0]
        key = press.key
        if isinstance(key, Keys):
            return key_names.get(key, key.value if key.value else str(key))
        return str(key)

    key_bindings = KeyBindings()

    @key_bindings.add("<any>")
    def _dispatch(event: Any) -> None:
        # One handler for every key. The pane is asked first; the container's
        # globals run only for keys it declines. This ordering, not the key
        # set, is what makes a query line usable.
        should_exit = state.dispatch_key(_key_name(event))
        state.tick()
        if should_exit:
            event.app.exit()
            return
        event.app.invalidate()

    tab_window = Window(
        FormattedTextControl(lambda: state.tab_fragments(), show_cursor=False),
        height=1,
        style="class:tab",
    )
    body_window = Window(
        FormattedTextControl(lambda: "\n".join(state.body_lines()), show_cursor=False),
        height=Dimension(weight=1),
        wrap_lines=False,
    )
    footer_window = Window(
        FormattedTextControl(lambda: state.footer_text(), show_cursor=False),
        height=1,
        style="class:footer",
    )

    app: Any = Application(
        layout=Layout(HSplit([tab_window, body_window, footer_window])),
        key_bindings=key_bindings,
        full_screen=True,
        style=style,
        refresh_interval=REFRESH_POLL_SECONDS,
        input=input,
        output=output,
    )

    def _before_render(application: Any) -> None:
        size = application.output.get_size()
        # Two rows belong to the tab bar and footer; the rest is pane body.
        state.set_viewport(columns=size.columns, rows=max(1, size.rows - 2))
        # Auto-refresh first: a pane's ``load()`` flushes any pending debounced
        # work, so ticking afterwards never issues the same request twice.
        state.maybe_auto_refresh()
        state.tick()

    app.before_render += _before_render
    return app, state


def run_browse(
    *,
    panes: Sequence[Pane] | None = None,
    config: Any = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the container until the user exits; return a process exit code.

    ``config`` is what the command line resolved, so the panes read the host
    and profile the user asked for. Passing ``None`` keeps the older
    behaviour: each pane resolves its own configuration.

    The terminal check happens before prompt_toolkit is imported or any byte
    is written, so a redirected stdout receives nothing at all. Exit restores
    the terminal through prompt_toolkit's own finalisation: alternate screen
    off, cursor visible, and the scrollback the container covered intact.
    """
    source = sys.stdin if stdin is None else stdin
    target = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    problem = terminal_problem(source, target)
    if problem is not None:
        print(
            f"lucent-cli: browse needs an interactive terminal ({problem}).",
            file=errors,
        )
        return 2
    app, _state = build_application(
        panes=list(panes) if panes is not None else None,
        config=config,
    )
    try:
        app.run()
    except KeyboardInterrupt:
        return 130
    return 0


__all__ = [
    "BrowseState",
    "CAPTURE_HINTS",
    "COMPACT_CAPTURE_HINTS",
    "COMPACT_HINTS",
    "HELP_LINES",
    "KEY_HINTS",
    "MODE_CAPTURING",
    "MODE_NAVIGATING",
    "NARROW_ACTIVE",
    "NARROW_WIDTH",
    "REFRESH_POLL_SECONDS",
    "build_application",
    "clip_text",
    "run_browse",
    "terminal_problem",
]
