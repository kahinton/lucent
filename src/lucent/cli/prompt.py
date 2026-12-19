"""Interactive line input for ``lucent-cli chat``.

readline gives a terminal a prompt and a history. It cannot give it a menu, a
toolbar, or a way to see which agent and model the next message will go to.
``prompt_toolkit`` supplies those, and this module is the only place in the CLI
that knows it exists.

Contracts
---------

* **Input only.** No REPL logic, no HTTP, no rendering of a turn. The REPL
  hands this module a label and gets one submitted line back.
* **Never imported at start-up.** ``main.py`` imports every command module,
  and this package ships inside the server image via the ``lucent*`` glob in
  the Dockerfile, so a module-scope import of this file would put
  ``prompt_toolkit`` into the server's import path for no reason. Callers
  import it inside the function that builds the interactive session, and treat
  ``ImportError`` as "this host has no menus".
* **A terminal is required.** :func:`build_session` returns ``None`` when
  stdin or stdout is not a TTY. The caller then keeps the readline loop, which
  is the only path that may run under a pipe or ``--json`` — and the reason
  the zero-ANSI contract holds.
* **Enter submits.** Multi-line input belongs to the REPL's ``\\`` and
  ``\"\"\"`` continuation, so prompt_toolkit's multiline mode stays off: Enter
  must always end the line, never insert a newline into it.
* **The state line reads; it never blocks.** The first toolbar line is a live
  summary of running work, filled by :class:`ChromeRefresher` — a background
  thread the REPL starts with a collector callable. This module performs no
  HTTP itself: the toolbar callable only reads the last snapshot, so a slow or
  dead server can never freeze a keystroke.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import has_completions
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.styles import Style

from lucent.cli.render import short_session_id

#: The local commands, in the order the menu lists them at an empty buffer.
#: ``repl.HELP_COMMANDS`` is the authority on what is handled; a test keeps the
#: two from drifting apart.
SLASH_COMMANDS: tuple[str, ...] = (
    "/help",
    "/agent",
    "/model",
    "/reasoning",
    "/approval",
    "/session",
    "/browse",
    "/clear",
    "/quit",
)

#: The one-line key affordance in the toolbar. ``/help`` leads so the slash
#: commands stay visible even when none of them is being typed.
HINT = "/help · Enter send · Tab complete · Ctrl-C cancel · Ctrl-D exit"

#: Used instead of :data:`HINT` when the full line would not fit. A hint cut
#: mid-word reads as a bug, and the entry banner names the same keys anyway.
COMPACT_HINT = "/help · Enter · Tab · ^C · ^D"

#: How a chat user opens the sections this summary counts, one keystroke from
#: the prompt. Appended to the second line, and dropped before the hint itself
#: is. ``/browse`` runs the same switcher, so the hint names the faster key.
#: The direct jumps are named here too, so the mapping is learnable from the
#: chrome alone — a shortcut nobody can discover is not a shortcut.
SECTION_HINT = "Ctrl-S sections · ⌥1-5 jump"
COMPACT_SECTION_HINT = "Ctrl-S · ⌥1-5"

#: How often the state line re-reads the server, and the floor it may never go
#: below. Seven small reads on a slow beat is a status line; on a fast one it
#: would be a poller behind every keystroke.
CHROME_REFRESH_SECONDS = 15.0
MIN_CHROME_REFRESH_SECONDS = 10.0

#: The application's repaint beat until the first snapshot lands. The fetch
#: itself runs at once on the refresher thread, but the toolbar only repaints
#: on the application's own tick; waiting for the 15s beat leaves ``state
#: loading`` on screen long after the numbers arrived. After the first
#: snapshot the beat drops to the steady one, so this is never the fetch
#: cadence.
FIRST_PAINT_SECONDS = 0.5

#: The pane's own wording for a number no cli-scoped endpoint exposes — the
#: queued-row scan that is the only approval count a CLI key can read.
COUNT_NOT_EXPOSED = "count not exposed"

#: The first line before the first snapshot, and when every source failed.
LOADING_LINE = "state loading"
UNAVAILABLE_LINE = "state unavailable"

#: The first line's fields, in display order, and the order in which a narrow
#: terminal gives them up. "need you" is the last to go: it is the only field
#: that implies an action.
STATE_FIELDS: tuple[str, ...] = (
    "running",
    "needs",
    "handoffs",
    "proposals",
    "schedules",
)
_STATE_DROP_ORDER: tuple[str, ...] = ("schedules", "proposals", "handoffs", "running")

#: What the toolbar prints when nothing has overridden the profile default.
DEFAULT_LABEL = "(default)"

#: Which candidate list completes the first argument of which command.
_ARGUMENT_SOURCES = {
    "/agent": "agent",
    "/model": "model",
    "/reasoning": "reasoning",
    "/approval": "approval",
    "/session": "session",
}

#: Dim, and nothing else: the toolbar is a status line, not decoration.
STYLE = Style.from_dict({"bottom-toolbar": "dim"})

#: Sentinel for :meth:`InteractiveSession.set_status`, where ``None`` means
#: "profile default" and must therefore be distinguishable from "unchanged".
_UNCHANGED = object()

#: Which completer attribute backs each candidate source.
_SOURCE_FIELDS = {
    "command": "commands",
    "agent": "agents",
    "model": "models",
    "reasoning": "reasoning",
    "approval": "approval",
    "session": "sessions",
}


@dataclass(frozen=True)
class Candidate:
    """One menu entry: the value inserted, and the text the menu shows.

    They differ where a value is not human-readable — a session id is a UUID
    but its row should read as ``3f2a1c9d  Yesterday's thread``. A plain
    string candidate is just ``Candidate(value=text)``.
    """

    value: str
    label: str = ""

    def shown(self) -> str:
        return self.label or self.value


def _as_candidates(values: Iterable[str | Candidate]) -> tuple[Candidate, ...]:
    """Normalise a caller's list of names or :class:`Candidate` objects."""
    normalised: list[Candidate] = []
    for item in values:
        if isinstance(item, Candidate):
            normalised.append(item)
        else:
            normalised.append(Candidate(value=str(item)))
    return tuple(normalised)


# ---------------------------------------------------------------------------
# Toolbar state
# ---------------------------------------------------------------------------


@dataclass
class Status:
    """What the toolbar says.

    Mutated in place, never replaced: the toolbar callable closes over this
    object, so a ``/agent`` switch is visible the moment the REPL writes it.
    ``reasoning`` and ``approval`` are ``None`` until a turn setting is known,
    and an unset one is omitted from the toolbar rather than invented.

    ``state_line`` turns on the first line — the live section summary. A
    directly constructed ``Status`` leaves it off, which keeps the toolbar a
    single line for callers that never asked for a server summary.
    ``counts`` is the last snapshot the refresher published; ``None`` means
    the first fetch has not finished yet.
    """

    agent: str | None = None
    model: str | None = None
    session_id: str = ""
    reasoning: str | None = None
    approval: str | None = None
    hint: str = HINT
    state_line: bool = False
    counts: ChromeCounts | None = None


@dataclass(frozen=True)
class ChromeCounts:
    """One snapshot of the section summary shown above the turn settings.

    Every field is ``None`` when its source could not be read, and renders as
    ``?`` — never as a zero, which would claim there is nothing to do. A field
    in :attr:`lower_bound` is a minimum rather than a total and carries a
    trailing ``+``; ``needs_note`` names why that field cannot be exact.
    """

    running: int | None = None
    needs: int | None = None
    handoffs: int | None = None
    proposals: int | None = None
    schedules: int | None = None
    lower_bound: frozenset[str] = frozenset()
    needs_note: str = ""


def _state_count(value: int | None, *, lower: bool) -> str:
    if value is None:
        return "?"
    return f"{value}+" if lower else str(value)


def _state_field(counts: ChromeCounts, field: str, *, with_note: bool = True) -> str:
    """One field of the section summary, in its full form.

    The nouns are singular for one and plural otherwise, and an unknown value
    is ``?`` in front of the plural — a field that failed is visible without
    being mistaken for a count.
    """
    lower = field in counts.lower_bound
    if field == "running":
        return f"{_state_count(counts.running, lower=lower)} running"
    if field == "needs":
        text = f"{_state_count(counts.needs, lower=lower)} need you"
        note = counts.needs_note if with_note else ""
        return f"{text} ({note})" if note else text
    value = getattr(counts, field)
    singular, plural = {
        "handoffs": ("handoff", "handoffs"),
        "proposals": ("proposal", "proposals"),
        "schedules": ("schedule", "schedules"),
    }[field]
    if value is None:
        return f"? {plural}"
    return f"{_state_count(value, lower=lower)} {singular if value == 1 else plural}"


def chrome_line1(counts: ChromeCounts | None, *, width: int = 0) -> str:
    """The live section summary, fitted to *width* columns.

    Degrading never cuts a field in half. With *width* known the line gives
    fields up from the least actionable end — schedules, proposals, handoffs,
    running — and only then drops the parenthetical note, so the honest
    caveat survives while the field it qualifies is still shown. When even
    that does not fit it renders nothing, which lets the toolbar fall back to
    the turn settings alone. A field that failed stays visible as ``?`` while
    its neighbours keep their numbers.
    """
    if counts is None:
        return LOADING_LINE
    if all(getattr(counts, name) is None for name in STATE_FIELDS):
        return UNAVAILABLE_LINE
    for with_note in (True, False):
        kept = list(STATE_FIELDS)
        while kept:
            line = " · ".join(
                _state_field(counts, name, with_note=with_note) for name in kept
            )
            if width <= 0 or len(line) <= width:
                return line
            droppable = [name for name in _STATE_DROP_ORDER if name in kept]
            if not droppable:
                break
            kept.remove(droppable[0])
    return ""


def chrome_lines(status: Status, *, width: int = 0) -> list[str]:
    """The toolbar as plain lines: the state summary, then the turn settings.

    Empty lines are omitted, so a terminal too narrow for a field does not get
    a blank row above the identity facts.
    """
    lines: list[str] = []
    if status.state_line:
        summary = chrome_line1(status.counts, width=width)
        if summary:
            lines.append(summary)
    lines.append(
        toolbar_text(
            status,
            width=width,
            section_hint=SECTION_HINT if status.state_line else "",
        )
    )
    return lines


def _fact_fields(status: Status, *, labelled: bool = True) -> list[tuple[str, str]]:
    """The toolbar's facts as ``(kind, text)`` pairs, in display order.

    ``kind`` names the whole field, which is what the narrow-terminal
    degradation drops: a field is either rendered in full or omitted, never
    cut to its label. The three identity facts lose their labels in the
    compact form; reasoning and approval keep theirs because they are the
    least guessable from context.
    """
    fields: list[tuple[str, str]] = [
        (
            "agent",
            f"agent {status.agent or DEFAULT_LABEL}"
            if labelled
            else (status.agent or DEFAULT_LABEL),
        ),
        (
            "model",
            f"model {status.model or DEFAULT_LABEL}"
            if labelled
            else (status.model or DEFAULT_LABEL),
        ),
    ]
    if status.session_id:
        short = short_session_id(status.session_id)
        fields.append(("session", f"session {short}" if labelled else short))
    if status.reasoning:
        fields.append(("reasoning", f"reasoning {status.reasoning}"))
    if status.approval:
        fields.append(("approval", f"approval {status.approval}"))
    return fields


def _facts(status: Status, *, labelled: bool = True) -> str:
    """The toolbar's facts, in a stable order: agent, model, session, turn."""
    return " · ".join(text for _kind, text in _fact_fields(status, labelled=labelled))


#: The order compact line two gives fields up in once the unlabelled facts
#: still overflow: the identity facts from the context end, then the turn
#: settings, approval last because it is the safety-relevant one.
_FACT_DROP_ORDER: tuple[str, ...] = (
    "session",
    "model",
    "agent",
    "reasoning",
    "approval",
)


def _fit_whole_fields(fields: list[tuple[str, str]], width: int) -> str:
    """Join *fields* for *width*, dropping whole fields until the line fits.

    A field is never cut to its label or to part of its value. At the floor
    the line is empty, which the toolbar renders as no line at all: the
    terminal cannot tell an intentionally short value from a clipped one, so
    an empty line is the only honest overflow.
    """
    kept = list(fields)
    while True:
        line = " · ".join(text for _kind, text in kept)
        if len(line) <= width:
            return line
        droppable = [
            kind for kind in _FACT_DROP_ORDER if any(k == kind for k, _ in kept)
        ]
        if not droppable:
            return ""
        victim = droppable[0]
        kept = [pair for pair in kept if pair[0] != victim]


def toolbar_text(status: Status, *, width: int = 0, section_hint: str = "") -> str:
    """The toolbar's second line: identity facts, turn settings, then hints.

    With *width* known, the hint is what gives way when the line would not
    fit — the facts come first, and a hint clipped mid-word is worse than a
    shorter one. *section_hint* is the affordance for opening the sections the
    state line summarises; it is the first thing dropped, before the key hint
    itself. If even the labelled facts overflow, the identity facts drop their
    labels so the two turn settings stay legible on an 80-column terminal
    instead of the line becoming one unreadable run. Only then are fields
    given up — whole, from :data:`_FACT_DROP_ORDER` — because a labelled value
    clipped to its label ("approval ask" -> "approval") reads as a broken
    setting rather than a narrow terminal.
    """
    fields = _fact_fields(status)
    facts = " · ".join(text for _kind, text in fields)
    hints: list[str] = []
    if section_hint:
        hints.append(f"{status.hint} · {section_hint}")
    hints.append(status.hint)
    if section_hint:
        hints.append(f"{COMPACT_HINT} · {COMPACT_SECTION_HINT}")
    if COMPACT_HINT not in hints:
        hints.append(COMPACT_HINT)
    if width <= 0:
        return f"{facts} · {hints[0]}"
    for hint in hints:
        line = f"{facts} · {hint}"
        if len(line) <= width:
            return line
    if len(facts) <= width:
        return facts
    return _fit_whole_fields(_fact_fields(status, labelled=False), width)


def _toolbar_width() -> int:
    """Columns the toolbar has, or 0 when nothing is rendering it."""
    try:
        from prompt_toolkit.application import get_app

        return max(0, int(get_app().output.get_size().columns))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 0


def toolbar_fragments(status: Status) -> list[tuple[str, str]]:
    """The toolbar as formatted text, which :data:`STYLE` renders dim.

    Both lines travel as one fragment: prompt_toolkit's formatted-text control
    splits on the newline, so the state summary and the turn settings share
    one style and one toolbar — no second rendering mechanism.
    """
    width = _toolbar_width()
    return [("class:bottom-toolbar", "\n".join(chrome_lines(status, width=width)))]


def prompt_message(
    status: Status, label: str
) -> Callable[[], list[tuple[str, str]]]:
    """The prompt's message: the chrome rows, then the prompt label.

    prompt_toolkit splits a multi-line message at its last newline: everything
    before it is painted on the rows immediately above the input, and the
    remainder becomes the prompt on the input line itself. That is what puts
    the two chrome rows directly over the prompt with no reserved gap, and —
    unlike the ``bottom_toolbar`` it replaces — it has no separate screen
    region to be pushed down by the input window.

    The completion menu is untouched: it is a float anchored at the cursor
    inside the input container, which still stretches over the rows the
    terminal reports below the cursor. An explicit height on the input window
    is what used to clip it.

    A callable, not text, so every render re-reads the live :class:`Status`:
    a ``/agent`` switch or a snapshot from the refresher paints without the
    session being rebuilt. *label* is kept on its own line so the input never
    runs into the second chrome row.
    """

    def message() -> list[tuple[str, str]]:
        # ``toolbar_fragments`` is the one producer of the chrome text;
        # the message adds the newline that separates it from the label.
        style, text = toolbar_fragments(status)[0]
        return [(style, f"{text}\n"), ("class:prompt", label)]

    return message


# ---------------------------------------------------------------------------
# Live state
# ---------------------------------------------------------------------------


class ChromeRefresher:
    """Fetch the state snapshot off the UI thread and publish it.

    ``collect`` is supplied by the caller and is the only thing that talks to
    the server; this class never imports a client. It runs on a daemon thread
    because the toolbar callable is evaluated inside prompt_toolkit's render
    pass, where a blocked socket freezes the prompt. :meth:`refresh_once` is
    the whole fetch-and-publish step, so its failure containment is testable
    without a thread.

    A collector that raises — any exception, including the one an unreachable
    server produces — becomes an empty snapshot: every field renders ``?``
    while the rest of the REPL is untouched.
    """

    def __init__(
        self,
        collect: Callable[[], ChromeCounts],
        apply: Callable[[ChromeCounts], None],
        *,
        seconds: float = CHROME_REFRESH_SECONDS,
    ) -> None:
        self._collect = collect
        self._apply = apply
        self.seconds = max(MIN_CHROME_REFRESH_SECONDS, float(seconds))
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the daemon thread; the first fetch is immediate."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="lucent-cli-state", daemon=True
        )
        self._thread.start()

    def request(self) -> None:
        """Ask for a fetch now without waiting for the interval."""
        self._wake.set()

    def stop(self, *, wait: bool = False) -> None:
        """Stop the thread. ``wait`` joins briefly, for tests."""
        self._stopped.set()
        self._wake.set()
        if wait and self._thread is not None:
            self._thread.join(timeout=1.0)

    def refresh_once(self) -> None:
        """Collect one snapshot and publish it, containing every failure."""
        try:
            snapshot = self._collect()
        except Exception:  # noqa: BLE001 — a status line must never break the REPL
            snapshot = ChromeCounts()
        try:
            self._apply(snapshot)
        except Exception:  # noqa: BLE001 — the toolbar callback is not ours to fail
            pass

    def _run(self) -> None:
        while not self._stopped.is_set():
            self.refresh_once()
            if self._stopped.is_set():
                return
            self._wake.wait(self.seconds)
            self._wake.clear()


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------


def fuzzy_rank(candidate: str, fragment: str) -> tuple[int, int, int] | None:
    """Rank *candidate* against *fragment*, or return ``None`` for no match.

    Lower is better. A prefix match beats a scattered subsequence match, and
    ties fall back to the shorter candidate, so ``/hlp`` still offers
    ``/help`` while ``/m`` puts ``/model`` ahead of anything longer.
    """
    lowered = candidate.lower()
    needle = fragment.lower()
    if not needle or lowered.startswith(needle):
        return (0, len(lowered), 0)
    position = 0
    gaps = 0
    previous = -1
    for char in needle:
        found = lowered.find(char, position)
        if found < 0:
            return None
        if previous >= 0:
            gaps += found - previous - 1
        previous = found
        position = found + 1
    return (1, gaps, len(lowered))


def split_completion_context(text: str) -> tuple[str, str] | None:
    """Return ``(fragment, source)`` for the token at the cursor.

    *source* is ``"command"`` at the start of the buffer, or ``"agent"``,
    ``"model"`` and ``"session"`` after the matching command. Only the first
    argument is completed: the commands take one word, so a second one gets no
    menu rather than a misleading one.
    """
    if not text.startswith("/") or "\n" in text:
        return None
    command, separator, tail = text.partition(" ")
    if not separator:
        return text, "command"
    source = _ARGUMENT_SOURCES.get(command.lower())
    if source is None:
        return None
    fragment = tail.lstrip()
    if " " in fragment:
        return None
    return fragment, source


class SlashCommandCompleter(Completer):
    """Complete slash commands and their first argument.

    Candidate lists are supplied by the caller as plain sequences — this
    module never talks to the server — and are filtered with
    :func:`fuzzy_rank` so a typo still finds the command it meant.
    """

    def __init__(
        self,
        *,
        commands: Sequence[str | Candidate] = SLASH_COMMANDS,
        agents: Sequence[str | Candidate] = (),
        models: Sequence[str | Candidate] = (),
        reasoning: Sequence[str | Candidate] = (),
        approval: Sequence[str | Candidate] = (),
        sessions: Sequence[str | Candidate] = (),
        limit: int = 10,
    ) -> None:
        self.commands = _as_candidates(commands)
        self.agents = _as_candidates(agents)
        self.models = _as_candidates(models)
        self.reasoning = _as_candidates(reasoning)
        self.approval = _as_candidates(approval)
        self.sessions = _as_candidates(sessions)
        self.limit = max(1, int(limit))

    def candidates(self, source: str) -> tuple[Candidate, ...]:
        """The raw candidate list behind *source*, empty when there is none."""
        return {
            "command": self.commands,
            "agent": self.agents,
            "model": self.models,
            "reasoning": self.reasoning,
            "approval": self.approval,
            "session": self.sessions,
        }.get(source, ())

    def set_candidates(
        self, source: str, values: Sequence[str | Candidate]
    ) -> None:
        """Replace one candidate list, as a picker's fetch completes.

        The list the menu offers is the one the picker just loaded, so tab
        completion gains names before the user asks for them a second time.
        """
        field = _SOURCE_FIELDS.get(source)
        if field is not None:
            setattr(self, field, _as_candidates(values))

    def get_completions(
        self, document: Any, complete_event: Any
    ) -> Iterable[Completion]:
        context = split_completion_context(document.text_before_cursor)
        if context is None:
            return
        fragment, source = context
        candidates = self.candidates(source)
        needle = fragment.lower()
        if needle:
            # A typed prefix outranks a scattered match, and when one exists the
            # scattered rows are dropped rather than merely ranked below it: a
            # two-letter fragment such as "/ag" must not also offer an
            # unrelated command that happens to contain both letters in order.
            prefixed = tuple(
                candidate
                for candidate in candidates
                if candidate.value.lower().startswith(needle)
                or candidate.shown().lower().startswith(needle)
            )
            if prefixed:
                candidates = prefixed
        ranked: list[tuple[tuple[int, int, int], int, Candidate]] = []
        for order, candidate in enumerate(candidates):
            rank = fuzzy_rank(candidate.value, fragment)
            if rank is None and candidate.shown() != candidate.value:
                # A session row is titled, and the title is worth matching.
                rank = fuzzy_rank(candidate.shown(), fragment)
            if rank is not None:
                ranked.append((rank, order, candidate))
        ranked.sort(key=lambda item: (item[0], item[1]))
        for _, _, candidate in ranked[: self.limit]:
            yield Completion(
                candidate.value,
                start_position=-len(fragment),
                display=candidate.shown(),
                display_meta=source,
            )


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def ctrl_c_action(buffer_text: str) -> str:
    """What Ctrl-C means at the prompt: ``"clear"`` a line, or ``"interrupt"``.

    A half-typed message is discarded first — losing a draft to an abort is
    the one thing a terminal user will not forgive. At an empty prompt the
    abort propagates, which is how the REPL prints ``^C`` and re-prompts.
    """
    return "clear" if buffer_text else "interrupt"


def build_key_bindings() -> KeyBindings:
    """The keys this prompt owns.

    Ctrl-A, Ctrl-E, Ctrl-K, Ctrl-D and Ctrl-L are deliberately untouched: they
    are readline muscle memory and prompt_toolkit already binds them to
    beginning-of-line, end-of-line, kill-line, delete-or-exit and clear-screen.

    Ctrl-S opens the inline section switcher. Tab is not used for it: Tab is
    completion's key and stealing it would break the menu. prompt_toolkit puts
    the terminal in raw mode with ``IXON`` cleared, so the tty delivers Ctrl-S
    as a key rather than stopping output. The prompt exits with
    :data:`SECTION_REQUEST`; :meth:`InteractiveSession.read` draws the
    switcher and prompts again, which is what keeps this binding from having
    to nest one prompt inside another.

    Alt-1..Alt-5 open a section directly and exit with the same kind of
    sentinel (:func:`section_jump_request`). A terminal delivers Alt-N as
    ``ESC`` followed by the digit, which prompt_toolkit parses as two keys, so
    the binding is written as that pair. The chord carries the same
    no-filter contract as Ctrl-S: it fires whatever the buffer holds, because
    a modifier chord can never be part of the typed message. Escape was
    already a meta prefix in the prompt's stock emacs bindings, so the pair
    does not add a new key wait.
    """
    bindings = KeyBindings()

    @bindings.add(SECTION_KEY)
    def _open_sections(event: Any) -> None:
        event.app.exit(result=SECTION_REQUEST)

    for number in range(1, SECTION_SHORTCUTS + 1):

        @bindings.add("escape", str(number))
        def _jump_to_section(event: Any, _index: int = number - 1) -> None:
            event.app.exit(result=section_jump_request(_index))

    @bindings.add("c-c")
    def _interrupt_or_clear(event: Any) -> None:
        buffer = event.current_buffer
        if ctrl_c_action(buffer.text) == "clear":
            buffer.reset()
            return
        event.app.exit(exception=KeyboardInterrupt(), style="class:aborting")

    @bindings.add("enter", filter=has_completions)
    def _accept_highlighted(event: Any) -> None:
        buffer = event.current_buffer
        state = buffer.complete_state
        if state is None or state.current_completion is None:
            # The menu is open but nothing is highlighted: this is a submit.
            buffer.validate_and_handle()
            return
        # The highlighted entry is already in the buffer. Close the menu
        # without reverting it — ``cancel_completion`` would restore the typed
        # fragment — and *then submit*: Enter always ends the line, and a menu
        # that swallowed the Enter looked like a dead prompt (type ``/hel``,
        # Tab, Enter and the command never ran).
        buffer.complete_state = None
        event.app.invalidate()
        buffer.validate_and_handle()

    @bindings.add("escape", filter=has_completions)
    def _dismiss_menu(event: Any) -> None:
        event.current_buffer.cancel_completion()

    return bindings


def build_pick_key_bindings() -> KeyBindings:
    """Keys while a picker menu is open: Enter selects and submits, Esc cancels.

    These are merged *after* :func:`build_key_bindings`, and prompt_toolkit
    gives the last matching binding precedence, so they override the ordinary
    menu behaviour only for the one prompt the picker runs.
    """
    bindings = KeyBindings()

    @bindings.add("enter")
    def _select(event: Any) -> None:
        buffer = event.current_buffer
        state = buffer.complete_state
        if state is not None and state.completions:
            if state.current_completion is None:
                # Nothing arrowed to yet: Enter still means "pick the first".
                buffer.complete_next()
            current = (
                buffer.complete_state.current_completion
                if buffer.complete_state is not None
                else None
            )
            if current is not None:
                buffer.apply_completion(current)
        buffer.validate_and_handle()

    @bindings.add("escape")
    def _cancel(event: Any) -> None:
        event.current_buffer.cancel_completion()
        # An empty result is the caller's "nothing was chosen" signal.
        event.app.exit(result="")

    return bindings


def _open_completion_menu(current: str | None = None) -> None:
    """Open the menu for a pre-filled buffer, highlighting *current* if given.

    ``Buffer.reset`` installs the default text without firing the text-changed
    event that ``complete_while_typing`` listens to, so a prefilled ``/agent ``
    would otherwise sit there with no menu until a key was pressed. When the
    caller names the value already in force, the matching row is selected so
    the arrow keys start from where the session is rather than from the top.

    Completion runs as a background task, so the selection is applied from the
    one-shot ``on_completions_changed`` handler when the rows arrive; a
    synchronous completer that already produced them is handled inline.
    """
    try:
        from prompt_toolkit.application import get_app

        app = get_app()
        buffer = app.current_buffer

        def _select(state: Any) -> bool:
            if state is None:
                return False
            for index, completion in enumerate(state.completions):
                if completion.text == current:
                    state.go_to_index(index)
                    app.invalidate()
                    break
            return True

        if not current:
            buffer.start_completion(select_first=False)
            return
        if _select(buffer.complete_state):
            return

        def _on_change(_buffer: Any) -> None:
            if _select(buffer.complete_state):
                buffer.on_completions_changed.remove_handler(_on_change)

        buffer.on_completions_changed.add_handler(_on_change)
        buffer.start_completion(select_first=False)
    except (ImportError, AttributeError, RuntimeError):
        # No application yet: the caller gets an empty menu instead of a crash.
        pass


# ---------------------------------------------------------------------------
# Inline sections
# ---------------------------------------------------------------------------
#
# Ctrl-S opens a small chooser over the prompt; picking one draws that section
# above the prompt until the user leaves it. Alt-1..Alt-5 skip the chooser and
# open a section directly, in the registry order the chooser lists. Both routes
# end in the same :meth:`InlineSections.choose`, so there is one render path and
# one return path. This is the same section set the
# ``lucent-cli browse`` container presents, built from the same panes and
# drawing through the same :class:`~lucent.cli.browse.BrowseState` — body
# rendering, pane-first key dispatch, capture detection and footer live there,
# not here. What is new here is only the terminal placement: an ordinary
# (non-full-screen) prompt_toolkit application, so the alternate screen is
# never entered and nothing earlier in the transcript is erased.

#: What the prompt exits with when Ctrl-S asks for the switcher. A NUL is not
#: typeable, so no submitted line can accidentally mean "open the sections".
SECTION_REQUEST = "\x00lucent:sections\x00"

#: The one keystroke that opens the switcher. Tab stays completion's key.
SECTION_KEY = "c-s"

#: How many direct-jump shortcuts exist, one per section in registry order.
#: Alt-1..Alt-5 map to the five sections the registry ships today. A registry
#: with more sections simply has no shortcut past this number; a smaller one
#: ignores the out-of-range jumps and shows the chooser instead.
SECTION_SHORTCUTS = 5

#: The sentinel prefix a direct jump exits the prompt with. Like
#: :data:`SECTION_REQUEST` it carries NULs, so no submitted line can mean it.
SECTION_JUMP_PREFIX = "\x00lucent:section:"


def section_jump_request(index: int) -> str:
    """The prompt's exit result for "open section *index*" (0-based)."""
    return f"{SECTION_JUMP_PREFIX}{int(index)}\x00"


def section_jump_index(line: str) -> int | None:
    """The section index a submitted *line* asked to jump to, or ``None``.

    Only a value produced by :func:`section_jump_request` matches: the
    sentinel is NUL-framed so a typed line cannot accidentally select a
    section.
    """
    if not line.startswith(SECTION_JUMP_PREFIX):
        return None
    body = line[len(SECTION_JUMP_PREFIX) :]
    if not body.endswith("\x00"):
        return None
    digits = body[:-1]
    if not digits.isdigit():
        return None
    return int(digits)


#: The chooser's heading and its single footer affordance.
CHOOSER_TITLE = "Sections"
CHOOSER_HINT = "up/down choose · Enter open · Esc cancel"

#: Logical names for the prompt_toolkit keys the chooser and the panes speak.
#: Key *identities* are matched first: ``Keys.ControlM`` reports ``c-m`` on the
#: wire but has always meant Enter to the pane contract, and ``Keys.ControlI``
#: is Tab.
_SECTION_KEY_NAMES: dict[str, str] = {
    "tab": "tab",
    "s-tab": "s-tab",
    "up": "up",
    "down": "down",
    "home": "home",
    "end": "end",
    "backspace": "backspace",
    "delete": "delete",
}


def section_key_name(event: Any) -> str:
    """Translate one prompt_toolkit key press to the pane contract's name."""
    from prompt_toolkit.keys import Keys

    key = event.key_sequence[0].key
    if isinstance(key, Keys):
        special = {
            Keys.Escape: "escape",
            Keys.ControlM: "enter",
            Keys.ControlI: "tab",
            Keys.BackTab: "s-tab",
            Keys.Up: "up",
            Keys.Down: "down",
            Keys.Home: "home",
            Keys.End: "end",
            Keys.ControlH: "backspace",
            Keys.Delete: "delete",
        }
        if key in special:
            return special[key]
        value = key.value or str(key)
        return _SECTION_KEY_NAMES.get(value, value)
    return str(key)


@dataclass(frozen=True)
class SectionEntry:
    """One selectable section: the pane, and the words the chooser shows."""

    key: str
    title: str
    pane: Any


def build_section_entries(panes: Sequence[Any] | None = None) -> tuple[SectionEntry, ...]:
    """Wrap *panes* — or the real registry — as chooser entries.

    The order is the registry's tab order, so the switcher and ``browse``
    present the same sections in the same order. Building panes is cheap and
    fetches nothing; a pane's ``load()`` happens when it is chosen.
    """
    if panes is None:
        from lucent.cli.panes import build_panes

        built: Sequence[Any] = build_panes()
    else:
        built = panes
    entries: list[SectionEntry] = []
    for pane in built:
        title = str(getattr(pane, "title", "") or getattr(pane, "key", "") or "Section")
        key = str(getattr(pane, "key", "") or title.lower())
        entries.append(SectionEntry(key=key, title=title, pane=pane))
    return tuple(entries)


class SectionChooser:
    """The small list Ctrl-S opens; arrow keys choose, Enter picks, Esc cancels.

    Pure state, so ``open/pick/cancel`` is testable without a terminal. The
    digits are a shortcut, matching the browse container's tab numbers.
    """

    def __init__(self, entries: Sequence[SectionEntry]) -> None:
        if not entries:
            raise ValueError("the section chooser needs at least one pane")
        self.entries = tuple(entries)
        self.index = 0

    def selected(self) -> SectionEntry:
        return self.entries[self.index]

    def move(self, delta: int) -> None:
        self.index = max(0, min(len(self.entries) - 1, self.index + delta))

    def handle_key(self, key: str) -> str | None:
        """Apply *key*; return ``"open"``, ``"cancel"`` or ``None``."""
        if key in ("up", "k"):
            self.move(-1)
            return None
        if key in ("down", "j"):
            self.move(1)
            return None
        if key in ("enter", "return"):
            return "open"
        if key in ("escape", "q"):
            return "cancel"
        if len(key) == 1 and key.isdigit():
            position = int(key) - 1
            if 0 <= position < len(self.entries):
                self.index = position
        return None

    def render(self, width: int = 0) -> list[str]:
        """The chooser as plain lines, one row per section.

        Each row carries the shortcut that opens it straight from the prompt,
        so the mapping is visible at the moment it is useful rather than
        living in documentation. Sections past :data:`SECTION_SHORTCUTS` have
        no shortcut and their rows end after the title.
        """
        lines = ["", f"  {CHOOSER_TITLE}", ""]
        title_width = max(len(entry.title) for entry in self.entries)
        for index, entry in enumerate(self.entries):
            marker = "> " if index == self.index else "  "
            row = f"  {marker}{entry.title:<{title_width}}"
            if index < SECTION_SHORTCUTS:
                row = f"{row}  ⌥{index + 1}"
            lines.append(row.rstrip())
        lines.append("")
        if width > 0:
            lines = [line[:width] for line in lines]
        return lines


class InlineSections:
    """The chooser and the chosen section, drawn in place above the prompt.

    ``view`` is ``None`` while choosing. Once a section is picked, everything
    about it — ``load()``/``render()``/``status()``, scrolling, auto-refresh,
    pane-first keys and the capture mode — is delegated to
    :class:`~lucent.cli.browse.BrowseState`, which is the rule the full-screen
    container already implements. Leaving a section exits the application, so
    its final frame stays on screen above the returning prompt.
    """

    def __init__(
        self,
        entries: Sequence[SectionEntry],
        *,
        start: int | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.chooser = SectionChooser(entries)
        self.view: Any = None
        self.entry: SectionEntry | None = None
        self._monotonic = monotonic
        self._wall = wall
        # A direct shortcut passes its section here, so the chooser is never
        # painted for a jump. An out-of-range index leaves the chooser up.
        if start is not None:
            self.open_at(start)

    @property
    def mode(self) -> str:
        return "choosing" if self.view is None else "section"

    @property
    def capturing(self) -> bool:
        """Whether the section being shown owns the keyboard (False while choosing)."""
        return bool(self.view is not None and self.view.capturing)

    def choose(self) -> SectionEntry:
        """Make the highlighted section active and fetch it through its pane."""
        from lucent.cli.browse import BrowseState

        self.entry = self.chooser.selected()
        self.view = BrowseState(
            [self.entry.pane],
            monotonic=self._monotonic,
            wall=self._wall,
        )
        return self.entry

    def open_at(self, index: int) -> SectionEntry | None:
        """Show the section at *index*, replacing any section already shown.

        This is the one place a shortcut becomes a view: it moves the chooser
        highlight and reuses :meth:`choose`, so a jump and a pick render and
        return identically. An out-of-range index is a no-op that returns
        ``None`` — a shortcut past the registry's last section leaves the
        chooser available rather than inventing an empty view.
        """
        if not 0 <= index < len(self.chooser.entries):
            return None
        self.chooser.index = index
        return self.choose()

    def cancel(self) -> None:
        """Return to choosing; only meaningful before a section was picked."""
        self.view = None
        self.entry = None

    def handle_key(self, key: str) -> bool:
        """Route one key; return whether the switcher should close.

        While choosing, the chooser owns every key. In a section the pane
        sees the key first and the container's bindings run only if it
        declines — ``q`` exits only when the section is not capturing input,
        and Escape closes a detail level before it leaves.
        """
        if self.view is None:
            action = self.chooser.handle_key(key)
            if action == "open":
                self.choose()
            return action == "cancel"
        return bool(self.view.dispatch_key(key))

    def tick(self) -> None:
        """Ask the section's pane for debounced work; contained by it."""
        if self.view is not None:
            self.view.tick()

    def body(self, columns: int, rows: int) -> list[str]:
        """The visible lines for the current size."""
        if self.view is None:
            return self.chooser.render(columns)
        self.view.set_viewport(columns=columns, rows=rows)
        return self.view.body_lines()

    def footer(self, columns: int) -> str:
        """The chooser's keys, or the section's status plus the matching hints."""
        if self.view is None:
            return CHOOSER_HINT
        return self.view.footer_text(columns)


def build_sections_application(
    viewer: InlineSections,
    *,
    input: Any = None,
    output: Any = None,
) -> Any:
    """Build the non-full-screen application that draws *viewer*.

    ``full_screen`` stays false on purpose: the alternate screen is what
    makes a viewer replace — and on a bad exit lose — the transcript. This
    application paints its rows at the cursor and leaves the last frame behind
    when it exits, so earlier output stays in native scrollback and the
    section stays readable after it is closed. The application is built here,
    never at import time, so ``lucent-cli --help`` pays nothing for it.
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Dimension, HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    from lucent.cli.browse import REFRESH_POLL_SECONDS

    size = {"columns": 80, "rows": 24}
    bindings = KeyBindings()

    @bindings.add("<any>")
    def _dispatch(event: Any) -> None:
        should_close = viewer.handle_key(section_key_name(event))
        if should_close:
            event.app.exit()
            return
        viewer.tick()
        event.app.invalidate()

    body_window = Window(
        FormattedTextControl(
            lambda: "\n".join(
                viewer.body(size["columns"], max(1, size["rows"] - 1))
            ),
            show_cursor=False,
        ),
        height=Dimension(weight=1),
        wrap_lines=False,
    )
    footer_window = Window(
        FormattedTextControl(lambda: viewer.footer(size["columns"]), show_cursor=False),
        height=1,
    )

    app: Any = Application(
        layout=Layout(HSplit([body_window, footer_window])),
        key_bindings=bindings,
        full_screen=False,
        input=input,
        output=output,
        refresh_interval=REFRESH_POLL_SECONDS,
    )

    def _before_render(application: Any) -> None:
        terminal = application.output.get_size()
        size["columns"] = max(20, int(terminal.columns))
        size["rows"] = max(2, int(terminal.rows))
        # The section's own beat, then debounced pane work; the same order
        # ``browse`` uses, so a load flushes pending work exactly once.
        if viewer.view is not None:
            viewer.view.maybe_auto_refresh()
        viewer.tick()

    app.before_render += _before_render
    return app


def run_sections(
    *,
    panes: Sequence[Any] | None = None,
    start: int | None = None,
    json_mode: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    input: Any = None,
    output: Any = None,
) -> int:
    """Open the inline section switcher; return a process exit code.

    Refusals happen before the application is built and before a byte is
    written to stdout, exactly as ``lucent-cli browse`` refuses: ``--json``
    is one object per line, and a pipe has no screen to draw above. A refused
    run returns 2 with one plain line on stderr and never blocks on a key.

    *start* is the 0-based section a direct shortcut asked for. It is applied
    through :meth:`InlineSections.open_at`, so the chooser is skipped but the
    section renders and returns exactly as a picked one does; an index past
    the registry falls back to the chooser.

    ``input``/``output`` are the prompt_toolkit objects a live prompt already
    owns; tests supply a pipe input and a dummy output. When they are absent
    the process's own streams are checked first.
    """
    source = sys.stdin if stdin is None else stdin
    target = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr

    if json_mode:
        print(
            "lucent-cli: the section switcher cannot render under --json.",
            file=errors,
        )
        return 2
    if input is None or output is None:
        from lucent.cli.browse import terminal_problem

        problem = terminal_problem(source, target)
        if problem is not None:
            print(
                "lucent-cli: the section switcher needs an interactive "
                f"terminal ({problem}).",
                file=errors,
            )
            return 2

    entries = build_section_entries(panes)
    if not entries:
        print("lucent-cli: no sections are available.", file=errors)
        return 2

    viewer = InlineSections(entries, start=start)
    try:
        build_sections_application(viewer, input=input, output=output).run()
    except KeyboardInterrupt:
        return 130
    return 0


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PromptState:
    """One prompt to answer: its label, and whether it continues a message."""

    prompt: str = "lucent> "
    continuation: bool = False


class InteractiveSession:
    """One terminal's prompt, reused for every line of a conversation."""

    def __init__(
        self,
        session: PromptSession,
        *,
        status: Status,
        history_path: Path | None,
        completer: SlashCommandCompleter | None = None,
        key_bindings: KeyBindings | None = None,
        chrome: Callable[[], ChromeCounts] | None = None,
        chrome_seconds: float = CHROME_REFRESH_SECONDS,
        sections: Callable[[], Sequence[Any]] | None = None,
    ) -> None:
        self._session = session
        self.status = status
        self.history_path = history_path
        self._completer = completer
        self._key_bindings = key_bindings
        #: The steady repaint beat, restored once the first snapshot lands.
        self._steady_refresh_seconds = max(
            MIN_CHROME_REFRESH_SECONDS, float(chrome_seconds)
        )
        #: The pane supplier for the inline switcher. ``None`` means the real
        #: registry, built when the switcher opens; a caller may inject panes
        #: (the REPL's seam, and the pty tests').
        self._sections = sections
        #: Built but not started: only :meth:`start_chrome` spends a thread,
        #: so a directly constructed session (the tests' fake) never does.
        self._chrome = (
            ChromeRefresher(chrome, self._apply_chrome, seconds=chrome_seconds)
            if chrome is not None
            else None
        )

    def start_chrome(self) -> None:
        """Begin the periodic state fetch."""
        if self._chrome is not None:
            self._chrome.start()

    def refresh_chrome(self) -> None:
        """Fetch a fresh snapshot soon. Returns immediately; never blocks."""
        if self._chrome is not None:
            self._chrome.request()

    def stop_chrome(self) -> None:
        """Stop the state fetch. Safe to call when it never started."""
        if self._chrome is not None:
            self._chrome.stop()

    def _apply_chrome(self, counts: ChromeCounts) -> None:
        # Called from the refresher thread. The first snapshot also ends the
        # short first-paint beat: from here on the application repaints on the
        # steady interval, which is what keeps an idle prompt quiet.
        first = self.status.counts is None
        self.status.counts = counts
        if first:
            self._set_refresh_interval(self._steady_refresh_seconds)
        # ``Application.invalidate`` is the documented thread-safe repaint
        # trigger, so a fresh snapshot paints the moment it lands instead of
        # waiting for the next ``refresh_interval`` tick — which is what makes
        # the post-turn refresh visible immediately. A session without a
        # running app (a test double, or the gap between two prompts) is a
        # no-op inside ``invalidate``; a failed repaint must never reach the
        # REPL.
        app = getattr(self._session, "app", None)
        if app is not None:
            try:
                app.invalidate()
            except Exception:  # noqa: BLE001 — a status line must not break the REPL
                pass

    def _set_refresh_interval(self, seconds: float) -> None:
        """Move the toolbar's repaint beat, for this prompt and the next."""
        try:
            self._session.refresh_interval = seconds
        except Exception:  # noqa: BLE001 — a test double may refuse the attribute
            pass
        app = getattr(self._session, "app", None)
        if app is not None:
            try:
                app.refresh_interval = seconds
            except Exception:  # noqa: BLE001 — the toolbar must not break the REPL
                pass

    def read(self, state: PromptState) -> str:
        """Read one submitted line.

        Ctrl-S makes the prompt exit with :data:`SECTION_REQUEST`, and
        Alt-1..Alt-5 with a :func:`section_jump_request`; the switcher is then
        drawn — at the chooser, or at the named section — and the same prompt
        is opened again below it. Nesting one prompt_toolkit application
        inside another is what this loop exists to avoid — the transcript
        between them stays intact.

        Raises ``EOFError`` on Ctrl-D and ``KeyboardInterrupt`` on a Ctrl-C at
        an empty prompt, exactly as ``input()`` does, so the REPL keeps one
        error contract for both input layers.
        """
        while True:
            # The chrome is part of the message, not a toolbar: prompt_toolkit
            # paints a multi-line message on the rows directly above the input,
            # so the identity and state lines hug the prompt by construction.
            line = self._session.prompt(
                message=prompt_message(self.status, state.prompt)
            )
            jump = section_jump_index(line)
            if jump is None and line != SECTION_REQUEST:
                return line
            # The chooser path keeps calling the no-argument entry point, so
            # Ctrl-S remains the same call it always was; only a jump names a
            # section.
            if jump is None:
                self.open_sections()
            else:
                self.open_sections(index=jump)

    def open_sections(self, index: int | None = None) -> int:
        """Draw the inline section switcher, then let the caller re-prompt.

        *index* is the 0-based section a direct shortcut named; ``None`` opens
        the chooser. Returns the switcher's exit code (0 for a normal close, 2
        when it could not run). A pane supplier that fails costs one reported
        line, never the REPL. The prompt's own input and output are handed
        over so the switcher draws on the terminal the prompt already owns.
        """
        panes: Sequence[Any] | None = None
        if self._sections is not None:
            try:
                panes = list(self._sections())
            except Exception as exc:  # noqa: BLE001 — a view must not end the REPL
                reason = str(exc).strip() or exc.__class__.__name__
                print(
                    f"lucent-cli: sections could not be prepared: {reason}",
                    file=sys.stderr,
                )
                return 2
        return run_sections(
            panes=panes,
            start=index,
            input=self._session.input,
            output=self._session.output,
        )

    def set_candidates(
        self, source: str, candidates: Sequence[str | Candidate]
    ) -> None:
        """Make *candidates* the menu's list for *source*, now and afterwards."""
        if self._completer is not None:
            self._completer.set_candidates(source, candidates)

    def pick(
        self,
        command: str,
        candidates: Sequence[Candidate | str],
        *,
        message: str = "",
        current: str | None = None,
    ) -> str | None:
        """Ask for one value with an inline menu, or return ``None``.

        The buffer is prefilled with ``"<command> "`` so the menu opens in
        place, over the normal prompt — no alternate screen, no scrollback
        loss. Enter submits the highlighted entry, Escape cancels. The value
        (not the typed line) is returned, so the caller never re-parses a
        command it just constructed. ``current`` names the value already in
        force so its row starts highlighted.
        """
        source = _ARGUMENT_SOURCES.get(command, "")
        self.set_candidates(source, candidates)

        pick_bindings = build_pick_key_bindings()
        merged = (
            merge_key_bindings([self._key_bindings, pick_bindings])
            if self._key_bindings is not None
            else pick_bindings
        )
        # ``prompt(key_bindings=...)`` writes the value back onto the session,
        # so the ordinary bindings are restored afterwards rather than
        # leaving the picker's Enter in force for every later line.
        previous = getattr(self._session, "key_bindings", None)
        try:
            text = self._session.prompt(
                message=message or f"{command} ",
                default=f"{command} ",
                key_bindings=merged,
                pre_run=lambda: _open_completion_menu(current),
            )
        finally:
            if previous is not None:
                self._session.key_bindings = previous

        if not isinstance(text, str):
            return None
        _, separator, tail = text.partition(" ")
        if not separator:
            return None
        return tail.strip() or None

    def set_status(
        self,
        *,
        agent: Any = _UNCHANGED,
        model: Any = _UNCHANGED,
        session_id: Any = _UNCHANGED,
        reasoning: Any = _UNCHANGED,
        approval: Any = _UNCHANGED,
        hint: Any = _UNCHANGED,
    ) -> None:
        """Update the toolbar, repainting it if the prompt is on screen.

        Fields left alone keep their value. Passing ``None`` for the agent or
        model is meaningful — it means the profile default — which is why
        "unchanged" needs its own sentinel.
        """
        changed = False
        for name, value in (
            ("agent", agent),
            ("model", model),
            ("session_id", session_id),
            ("reasoning", reasoning),
            ("approval", approval),
            ("hint", hint),
        ):
            if value is not _UNCHANGED:
                setattr(self.status, name, value)
                changed = True
        if not changed:
            return
        app = getattr(self._session, "app", None)
        if app is not None and getattr(app, "is_running", False):
            app.invalidate()

    def save_history(self) -> None:
        """Keep the history file private, matching the readline path.

        ``FileHistory`` appends on every accepted line, so there is nothing to
        flush; permissions are the one thing it does not maintain itself.
        """
        if self.history_path is None:
            return
        try:
            if self.history_path.exists():
                os.chmod(self.history_path, 0o600)
        except OSError:
            pass


def _is_tty(stream: TextIO | None) -> bool:
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, ValueError):
        return False


# The input window is deliberately left unpinned. The chrome is now part of
# the prompt message, which prompt_toolkit paints on the rows directly above
# the input, so nothing below the input can push it away. Pinning the window
# (``dont_extend_height`` plus an explicit height) capped the input container
# to the content height, which is what clipped the completion menu — a float
# that paints into the container's rows — to a single row.


def build_session(
    *,
    status: Status,
    history_path: Path | None = None,
    commands: Sequence[str] = SLASH_COMMANDS,
    agents: Sequence[str] = (),
    models: Sequence[str] = (),
    reasoning: Sequence[str] = (),
    approval: Sequence[str] = (),
    sessions: Sequence[str] = (),
    chrome: Callable[[], ChromeCounts] | None = None,
    chrome_seconds: float = CHROME_REFRESH_SECONDS,
    sections: Callable[[], Sequence[Any]] | None = None,
) -> InteractiveSession | None:
    """Build the prompt, or ``None`` when this process has no terminal.

    ``None`` is the fallback signal, not a failure: the caller keeps the
    readline loop, which is the path a pipe, a ``--json`` run and a
    programmatic ``input_fn`` all take. *chrome* is the collector for the
    live state line; when it is absent the chrome shows the identity line
    with no section summary, and no thread is started. *sections* supplies
    the panes for the Ctrl-S switcher; ``None`` builds the real registry on
    first use.
    """
    if not (_is_tty(sys.stdin) and _is_tty(sys.stdout)):
        return None

    history: History = InMemoryHistory()
    if history_path is not None:
        try:
            history_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            pass
        history = FileHistory(str(history_path))

    completer = SlashCommandCompleter(
        commands=commands,
        agents=agents,
        models=models,
        reasoning=reasoning,
        approval=approval,
        sessions=sessions,
    )
    bindings = build_key_bindings()
    interval = max(MIN_CHROME_REFRESH_SECONDS, float(chrome_seconds))
    # Until the first snapshot lands the application repaints on a short beat,
    # so counts that arrive in a second or two are not hidden until the 15s
    # tick. The fetch cadence itself never changes; this is only the repaint.
    first_paint = chrome is not None and status.counts is None
    session = PromptSession(
        completer=completer,
        # The menu is the point: it must appear while typing, not only on Tab.
        complete_while_typing=True,
        # No rows are reserved below the input. The menu is a float that draws
        # over the rows the input container already owns, so nothing is
        # reserved for it; reserving rows would also make the done frame that
        # many rows tall, scrolling blank lines into the transcript per turn.
        reserve_space_for_menu=0,
        # fish-style trailing suggestion from what this host typed before.
        auto_suggest=AutoSuggestFromHistory(),
        history=history,
        key_bindings=bindings,
        style=STYLE,
        # The REPL owns multi-line input: Enter submits, never inserts.
        multiline=False,
        # Repaint the chrome on the state line's own beat. Without chrome
        # there is nothing to refresh, so the prompt keeps its default.
        refresh_interval=(
            FIRST_PAINT_SECONDS if first_paint else (interval if chrome is not None else 0)
        ),
    )
    interactive = InteractiveSession(
        session,
        status=status,
        history_path=history_path,
        completer=completer,
        key_bindings=bindings,
        chrome=chrome,
        chrome_seconds=interval,
        sections=sections,
    )
    if chrome is not None:
        interactive.start_chrome()
    return interactive


__all__ = [
    "CHROME_REFRESH_SECONDS",
    "COMPACT_HINT",
    "COMPACT_SECTION_HINT",
    "COUNT_NOT_EXPOSED",
    "CHOOSER_HINT",
    "CHOOSER_TITLE",
    "Candidate",
    "ChromeCounts",
    "ChromeRefresher",
    "DEFAULT_LABEL",
    "FIRST_PAINT_SECONDS",
    "HINT",
    "InlineSections",
    "InteractiveSession",
    "LOADING_LINE",
    "MIN_CHROME_REFRESH_SECONDS",
    "PromptState",
    "SECTION_HINT",
    "SECTION_JUMP_PREFIX",
    "SECTION_KEY",
    "SECTION_REQUEST",
    "SECTION_SHORTCUTS",
    "SLASH_COMMANDS",
    "STATE_FIELDS",
    "SectionChooser",
    "SectionEntry",
    "SlashCommandCompleter",
    "Status",
    "UNAVAILABLE_LINE",
    "build_key_bindings",
    "build_pick_key_bindings",
    "build_section_entries",
    "build_sections_application",
    "build_session",
    "chrome_line1",
    "chrome_lines",
    "ctrl_c_action",
    "fuzzy_rank",
    "prompt_message",
    "run_sections",
    "section_jump_index",
    "section_jump_request",
    "section_key_name",
    "split_completion_context",
    "toolbar_fragments",
    "toolbar_text",
]
