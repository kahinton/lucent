"""Terminal rendering for the chat event stream.

The renderer is deliberately *display only*: it receives the decoded SSE
payloads the server already documented and writes them to a stream. It never
talks to the network and never decides whether a tool may run — the REPL owns
interaction prompts and the transport owns the wire.

Three properties matter more than decoration:

* **Incremental text.** ``text_delta`` chunks are written as they arrive, with
  the line buffer only held long enough to wrap at the real terminal width or
  to recognise a fenced code block.
* **The resume trap.** ``text_delta`` is live-only and is never replayed on a
  reconnect; the server instead synthesizes one ``message`` event carrying the
  full assistant text. Rendering both verbatim doubles the turn. The renderer
  reconciles them: a ``message`` that equals or extends what was already
  streamed contributes only its missing tail, and a duplicate contributes
  nothing.
* **No terminal control when it is not a terminal.** ``stdout`` that is not a
  TTY gets plain text with no ANSI escapes, no activity line, and no cursor
  manipulation. ``NO_COLOR`` and ``--no-color`` suppress colour on a TTY too,
  and with it the redrawn activity line.

Turns are executed asynchronously, so the gap between submitting and the first
``text_delta`` is real and can be seconds long. On a colour terminal the
renderer paints an in-place ``working 1.2s`` line during that gap and erases it
the moment output begins; the repaint is driven by a timer, never by touching
the socket.

Width-aware wrapping uses ``shutil.get_terminal_size()`` for a TTY. A pipe gets
unwrapped output so redirecting a reply never reflows it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TextIO

# -- ANSI palette -----------------------------------------------------------
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
REVERSE = "\x1b[7m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
CYAN = "\x1b[36m"
MAGENTA = "\x1b[35m"

#: Return to column zero and erase to the end of the line. Used to repaint a
#: single status line in place and to remove it before real output starts.
CLEAR_LINE = "\r\x1b[K"

#: How often the activity line is repainted. The ceiling is 250 ms so a stalled
#: turn never looks frozen; 200 ms leaves headroom under that.
WAITING_INTERVAL = 0.2

#: Hard cap on tool arguments/output folded into a chip, so a whole file passed
#: to an edit tool cannot become one enormous line even with no terminal width.
TOOL_TEXT_LIMIT = 200

#: Used when the stream is not a TTY (no wrapping) or the size is unknown.
FALLBACK_WIDTH = 80

#: A fenced code block opener/closer: up to three spaces of indent, then a run
#: of at least three backticks or tildes, then an optional info string.
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")

#: The leading forms a *direct* tool failure takes. Quoted error text inside a
#: successful result must not be mistaken for a failure, so only a prefix
#: counts. Mirrors the conservative half of ``db.tool_audit`` without importing
#: the database layer into the CLI.
_TOOL_ERROR_RE = re.compile(
    r"^(?:error calling tool\b|error:"
    r"|unauthorized\b|http 401\b|status_code=401\b"
    r"|tool is not allowed\b|failed to fetch\b|typeerror: fetch failed\b)",
    re.IGNORECASE,
)

#: How many columns the code-block frame occupies before the content starts.
_FRAME_PREFIX = "  │ "
_FRAME_RULE = "═" * 6

#: Below this width the entry banner drops styling and separator spacing.
BANNER_MIN_WIDTH = 60

#: How much of a session id the banner shows; the full id is in ``/session``.
BANNER_SHORT_ID = 8

#: The one-line affordance under the header: what to type next. The REPL
#: supplies its own, generated from its command table, in
#: :attr:`BannerInfo.affordance`; this is the fallback for a caller that
#: renders a banner on its own.
BANNER_AFFORDANCE = (
    '/help for commands · Tab completes · Ctrl-D to exit · \\ or """ for multi-line'
)


def _isatty(stream: TextIO | None) -> bool:
    try:
        return bool(stream is not None and stream.isatty())  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        return False


def _no_color_requested() -> bool:
    """``NO_COLOR`` is honoured when present and non-empty (no-color.org)."""
    value = os.environ.get("NO_COLOR")
    return value is not None and value.strip() != ""


def _terminal_width() -> int:
    try:
        return max(20, int(shutil.get_terminal_size().columns))
    except (OSError, ValueError):
        return FALLBACK_WIDTH


def _one_line(value: Any) -> str:
    """Collapse any event field into one display line."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    return " ".join(text.split())


def _clip(text: str, width: int) -> str:
    """Truncate *text* to *width* columns, marking the cut with an ellipsis."""
    if width <= 0 or len(text) <= width:
        return text
    if width == 1:
        return text[:1]
    return text[: width - 1] + "…"


def _tool_ok(event: dict[str, Any]) -> bool:
    """Whether a ``tool_result`` reports success.

    The live payload carries only ``tool`` and ``output``, so a failure is
    recognised from an explicit field when the server sends one and otherwise
    from the direct-error prefixes in the output. Anything else is a success:
    a phrase such as "error" quoted inside a file listing is not a failure.
    """
    for key in ("ok", "success"):
        value = event.get(key)
        if isinstance(value, bool):
            return value
    if _one_line(event.get("error")):
        return False
    return _TOOL_ERROR_RE.match(_one_line(event.get("output"))) is None


def _turn_state(outcome: str, status: str | None) -> str:
    """One word for how a turn ended, for the footer line."""
    if outcome == "cancelled" or status == "cancelled":
        return "cancelled"
    if status in ("failed", "interrupted"):
        return status
    if outcome == "error":
        return "failed"
    return "completed"


@dataclass(frozen=True)
class BannerInfo:
    """Everything the entry banner states, resolved by the caller.

    The renderer stays display-only: identity, session state, and the model
    come from the command, which is the only layer allowed to talk to the wire.
    """

    version: str
    host: str
    #: A rendered identity line, or ``None`` when no credential is configured.
    identity: str | None = None
    agent: str | None = None
    model: str | None = None
    session_id: str = ""
    session_created: bool = False
    session_title: str | None = None
    #: The hint line under the facts. The REPL fills it from its own command
    #: table so the banner and ``/help`` cannot name different commands; a
    #: caller that leaves it unset gets :data:`BANNER_AFFORDANCE`.
    affordance: str | None = None


def short_session_id(session_id: str, length: int = BANNER_SHORT_ID) -> str:
    """The leading slice of a session id, for a header that stays one line."""
    text = (session_id or "").strip()
    if len(text) <= length:
        return text
    return text[:length]


def banner_lines(info: BannerInfo, *, width: int = 0) -> list[str]:
    """Build the header lines: four facts, then the affordance line.

    No box drawing: the banner is plain lines so a narrow or broken terminal
    cannot leave it half-drawn, and every line is clipped to *width* when one
    is known.
    """
    agent = _one_line(info.agent) or "(profile default)"
    model = _one_line(info.model) or "(profile default)"
    state = "NEW" if info.session_created else "RESUMED"
    session = f"session {state} {short_session_id(info.session_id)}".rstrip()
    title = _one_line(info.session_title)
    if title:
        if width > 0:
            # Clip the title, not the line, so the closing quote survives.
            room = width - len(session) - len(' · ""')
            if room < 4:
                title = ""
            elif len(title) > room:
                title = title[: room - 1].rstrip() + "…"
        if title:
            session = f'{session} · "{title}"'

    lines = [
        f"Lucent {_one_line(info.version)} · {_one_line(info.host)}",
        _one_line(info.identity) or "not signed in — run lucent-cli auth login",
        f"agent {agent} · model {model}",
        session,
        info.affordance or BANNER_AFFORDANCE,
    ]
    if width > 0:
        lines = [_clip(line, width) for line in lines]
    return lines


def write_json_event(stream: TextIO, event: dict[str, Any], seq: int | None) -> None:
    """Write one machine-readable event line (``chat --json``).

    The envelope is stable across every event type: ``seq`` is always present
    (``null`` for frames the server sends without an ``id:``) and the event's
    own fields are copied verbatim. That lets a consumer switch on ``type``
    without first having to learn a different shape per frame.
    """
    payload: dict[str, Any] = {"seq": seq, "type": event.get("type")}
    for key, value in event.items():
        if key != "type":
            payload[key] = value
    stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    stream.flush()


class Renderer:
    """Render one conversation's live event stream to a text stream."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        color: bool | None = None,
        width: int | None = None,
        interactive: bool | None = None,
        clock: Callable[[], float] | None = None,
        wait_interval: float = WAITING_INTERVAL,
    ) -> None:
        self.stream = stream if stream is not None else sys.stdout
        tty = _isatty(self.stream)
        self.interactive = tty if interactive is None else bool(interactive)
        if color is None:
            color = tty and not _no_color_requested()
        self.color = bool(color)
        if width is None:
            width = _terminal_width() if tty else 0
        self.width = max(0, int(width))

        # Every write goes through one re-entrant lock: the activity line is
        # repainted from a timer thread, and it must never land inside a line
        # the event reader is half-way through writing.
        self._lock = threading.RLock()

        # Assistant text state. ``_streamed_text`` is what text_delta produced;
        # it is what makes the synthesized resume ``message`` incremental
        # rather than a duplicate.
        self._streamed_text = ""
        self._pending = ""
        self._line_open = False
        self._col = 0

        # Code fence state.
        self._in_fence = False
        self._fence_lang = ""

        # Reasoning is held until it can be collapsed into one dim line. On a
        # terminal that line is repainted in place as deltas arrive; on a pipe
        # it is emitted once, when a boundary (text, a chip, the end) is hit.
        # Kept as one running string so a repaint per delta stays linear.
        self._reasoning = ""
        self._reasoning_live = False

        # Tool timings, keyed by name and kept in call order, so a result can
        # report how long its call took even when the server sends no duration.
        self._tool_started: dict[str, list[float]] = {}

        # Activity line state. The timer only observes elapsed time; it never
        # reads the stream, so a stalled socket is exactly when it keeps going.
        self._clock = clock if clock is not None else time.monotonic
        self._wait_interval = max(0.01, float(wait_interval))
        self._waiting = False
        self._wait_started = 0.0
        self._wait_stop = threading.Event()
        self._wait_thread: threading.Thread | None = None

        self.wrote_anything = False

    # -- public API --------------------------------------------------------

    def handle(self, event: dict[str, Any], seq: int | None = None) -> None:
        """Render one decoded SSE payload."""
        if not isinstance(event, dict):
            return
        etype = str(event.get("type") or "")
        if etype in ("usage", ""):
            # ``usage`` is persisted for accounting and suppressed by the
            # viewer; if one slips through it must not be rendered.
            return
        if etype == "text_delta":
            self._on_text_delta(str(event.get("text") or ""))
        elif etype == "message":
            self._on_message(str(event.get("text") or ""))
        elif etype == "reasoning":
            self._on_reasoning(str(event.get("text") or ""))
        elif etype == "tool_call":
            self._tool_call(event)
        elif etype == "tool_result":
            self._tool_result(event)
        elif etype == "error":
            self._error_line(str(event.get("error") or "Unknown error"))
        elif etype in ("tool_approval_request", "user_question"):
            self.interaction_card(event)
        elif etype in ("tool_approval_result", "user_question_result"):
            self._interaction_result(event)
        elif etype == "subagent_report":
            self._delegated(event)
        elif etype == "hook_context":
            # The server names the hook in ``hook`` and the injection summary in
            # ``text`` (the same fields the web UI reads). ``name``/``summary``
            # are kept as fallbacks for older payloads.
            self._chip(
                "·",
                event.get("hook") or event.get("name") or "hook",
                event.get("text") or event.get("summary") or event.get("detail"),
            )
        elif etype == "turn_finished":
            self._turn_finished(event)
        elif etype == "done":
            self.finish()
        elif etype == "session":
            # Handshake: session/turn ids are transport state, not transcript.
            return
        # Unknown event types are future server additions; ignoring one is
        # better than crashing a live turn over a chip we do not know yet.

    def interaction_card(self, event: dict[str, Any]) -> None:
        """Print a tool-approval or clarifying-question card.

        The REPL prints the card and then prompts; the card itself never
        answers anything and never auto-approves.
        """
        self._finish_text_line()
        self._flush_reasoning()
        kind = str(event.get("type") or "")
        if kind == "tool_approval_request":
            title = f"tool approval: {_one_line(event.get('tool')) or 'unknown'}"
            risk = _one_line(event.get("risk"))
            if risk:
                title += f" · risk {risk}"
        else:
            header = _one_line(event.get("header"))
            title = f"question: {header}" if header else "question"
        # Reverse video on the title makes a card unmistakable in scrollback:
        # it is the one event that stops and waits for a person.
        self._write(self._style("  ╭─ " + title, REVERSE) + "\n")
        if kind == "tool_approval_request":
            detail = _one_line(event.get("input"))
            if detail:
                self._write(self._style("  │ ", DIM) + self._fit(detail) + "\n")
        else:
            questions = event.get("questions")
            if not isinstance(questions, list) or not questions:
                questions = [event]
            for index, question in enumerate(questions, 1):
                if not isinstance(question, dict):
                    continue
                label = f"Q{index}: " if len(questions) > 1 else ""
                self._write(
                    "  │ " + label + _one_line(question.get("question")) + "\n"
                )
                for choice_index, choice in enumerate(question.get("choices") or [], 1):
                    if isinstance(choice, dict):
                        text = _one_line(choice.get("label"))
                        recommended = " (recommended)" if choice.get("recommended") else ""
                    else:
                        text = _one_line(choice)
                        recommended = ""
                    self._write(f"  │   {choice_index}) {self._fit(text)}{recommended}\n")
                if question.get("allow_free_form"):
                    self._write("  │   (free-form answer allowed)\n")
        # State the keys: the prompt below the card is the only other place
        # this is discoverable, and it can scroll away from the card itself.
        if kind == "tool_approval_request":
            keys = "y approve · a always · Enter deny · Ctrl-C deny"
        else:
            keys = "number chooses · text answers · Enter skips · Ctrl-C skips"
        self._write(self._style("  │ keys: " + keys, DIM) + "\n")
        self._write(self._style("  ╰─", DIM) + "\n")

    def note(self, message: str) -> None:
        """A one-line status notice (cancellation, delivery failure, …)."""
        self._finish_text_line()
        self._flush_reasoning()
        self._write(message.rstrip("\n") + "\n")

    def banner(self, info: BannerInfo) -> None:
        """Print the entry header before the first prompt.

        A terminal is required: piped output and ``--json`` stay byte-clean, so
        a stream that is not a TTY gets nothing at all. Styling degrades to
        plain text below :data:`BANNER_MIN_WIDTH` columns, where dim escapes
        and ellipsis-adjacent layout would only cost room.
        """
        if not self.interactive:
            return
        self._finish_text_line()
        self._flush_reasoning()
        narrow = 0 < self.width < BANNER_MIN_WIDTH
        for line in banner_lines(info, width=self.width):
            styled = line if (narrow or not self.color) else self._style(line, DIM)
            self._write(styled + "\n")
        self.wrote_anything = True

    def command_echo(self, line: str, *, prefix: str = "lucent/> ") -> None:
        """Echo a local slash command under its own prompt prefix.

        A terminal echoes what was typed, so this is display-only bookkeeping
        that separates a command from the transcript in scrollback. Piped and
        machine output never sees it: a command never becomes a user message.
        """
        if not self.interactive:
            return
        self._finish_text_line()
        self._flush_reasoning()
        if self.color:
            self._write(self._style(self._fit(prefix + line), DIM) + "\n")
        else:
            self._write(prefix + line + "\n")

    # ``help_text`` used to live here as a hand-written list. It moved to
    # ``lucent.cli.repl.help_text``, which renders the command table the loop
    # actually dispatches, so the display layer cannot list a stale command.

    # -- turn liveness -----------------------------------------------------

    def liveness_enabled(self) -> bool:
        """True when activity may be painted without corrupting the output.

        That is a real terminal *with* colour. A pipe has no cursor to return
        to, and ``--no-color``/``NO_COLOR`` opts out of escaping entirely, so
        both get silence rather than carriage-return traffic.
        """
        return bool(self.interactive and self.color)

    @staticmethod
    def waiting_text(elapsed: float) -> str:
        """The activity line's content for *elapsed* seconds."""
        return f"working {max(0.0, elapsed):.1f}s"

    def start_waiting(self) -> None:
        """Begin the ``working Ns`` line until the first visible event.

        The timer thread only reads the clock and paints one line; it never
        touches the transport, so it cannot stall or observe the stream. It is
        a no-op wherever :meth:`liveness_enabled` is false.
        """
        if not self.liveness_enabled():
            return
        with self._lock:
            if self._waiting:
                return
            self._waiting = True
            self._wait_started = self._clock()
            self._wait_stop.clear()
            thread = threading.Thread(
                target=self._wait_loop,
                name="lucent-cli-waiting",
                daemon=True,
            )
            self._wait_thread = thread
        # Paint the first frame here, on the caller's thread, so the screen
        # acknowledges the submit immediately instead of after one interval.
        self._paint_waiting()
        thread.start()

    def stop_waiting(self) -> None:
        """Erase the activity line. Idempotent, and safe before it ever ran."""
        with self._lock:
            was_waiting = self._waiting
            self._waiting = False
            thread = self._wait_thread
            self._wait_thread = None
        if not was_waiting:
            return
        self._wait_stop.set()
        if thread is not None and thread is not threading.current_thread():
            # The loop body is one short write; this join returns immediately.
            # It is here so the clear below can never be overtaken by a tick.
            thread.join(timeout=1.0)
        with self._lock:
            self._write(CLEAR_LINE)

    def _paint_waiting(self) -> None:
        with self._lock:
            if not self._waiting:
                return
            self._write(
                CLEAR_LINE
                + self._style(
                    self.waiting_text(self._clock() - self._wait_started), DIM
                )
            )

    def _wait_loop(self) -> None:
        while not self._wait_stop.wait(self._wait_interval):
            self._paint_waiting()

    def turn_footer(
        self,
        elapsed: float,
        *,
        outcome: str = "ok",
        status: str | None = None,
        oneshot: bool = False,
    ) -> None:
        """One dim line after a turn: how long, how it ended, what next.

        Terminal-only, like the banner: a pipe or a machine consumer gets no
        summary line that is not part of the reply. The caller decides whether
        the turn ever started, because a rejected submit must show nothing.
        """
        if not self.interactive:
            return
        self._finish_text_line()
        self._flush_reasoning()
        parts = [
            f"turn {max(0.0, elapsed):.1f}s",
            _turn_state(outcome, status),
        ]
        if not oneshot:
            parts.append("type a message to continue · Ctrl-D to exit")
        self._write(self._style(" · ".join(parts), DIM) + "\n")

    def finish(self) -> None:
        """Flush buffered text, close any code block, and end the turn.

        Per-turn state is reset here so the same renderer can serve the next
        message in an interactive session: a previous turn's streamed text must
        never make the next turn's synthesized ``message`` look like a
        duplicate, and a previous turn's tool timings must never leak into the
        next turn's durations.
        """
        self.stop_waiting()
        self._drain(full=True)
        self._flush_reasoning()
        if self._in_fence:
            self._write(self._style("  ╰" + _FRAME_RULE, DIM) + "\n")
        self._in_fence = False
        self._fence_lang = ""
        self._streamed_text = ""
        self._pending = ""
        self._line_open = False
        self._col = 0
        self._reasoning = ""
        self._reasoning_live = False
        self._tool_started.clear()
        try:
            self.stream.flush()
        except (AttributeError, ValueError):
            pass

    # -- text --------------------------------------------------------------

    def _on_text_delta(self, text: str) -> None:
        if not text:
            return
        self._streamed_text += text
        self._feed(text)

    def _on_reasoning(self, text: str) -> None:
        """Reasoning is shown as it arrives, collapsed onto one dim line."""
        if not text:
            return
        self._reasoning += text
        if self.liveness_enabled():
            # In-place repaint is a cursor trick: it needs the same gate as the
            # activity line. Without colour the block is emitted once, plain,
            # at the next boundary instead.
            self._paint_reasoning()

    def _on_message(self, text: str) -> None:
        """Reconcile a full ``message`` frame against streamed deltas.

        Live turns stream deltas and then may receive a synthesized full
        message; a resume replays the synthesized message with no deltas at
        all. Both must produce the text exactly once. The full message is
        authoritative, so only the part not already written is fed through;
        an equal or shorter duplicate contributes nothing.
        """
        if not text:
            return
        if not self._streamed_text:
            self._streamed_text = text
            self._feed(text)
            return
        if text == self._streamed_text:
            return
        if text.startswith(self._streamed_text):
            tail = text[len(self._streamed_text) :]
            self._streamed_text = text
            self._feed(tail)
            return
        if self._streamed_text.startswith(text):
            # A truncated duplicate of text already on screen.
            return
        # A divergent full message after deltas: the deltas are what was
        # streamed to the user, and reprinting the whole message would double
        # the turn. Trust the incremental text.
        return

    def _feed(self, text: str) -> None:
        # A live reasoning line has no trailing newline; settle it before prose
        # can land on top of it. Buffered (piped) reasoning is emitted here too,
        # so a pipe reads thinking-before-answer rather than after the turn.
        if self._reasoning or self._reasoning_live:
            self._flush_reasoning()
        self._pending += text
        self._drain(full=False)

    def _drain(self, *, full: bool) -> None:
        while True:
            newline = self._pending.find("\n")
            if newline < 0:
                break
            line = self._pending[:newline]
            self._pending = self._pending[newline + 1 :]
            self._emit_line(line)
        if full:
            if self._pending:
                self._emit_line(self._pending)
                self._pending = ""
            self._newline_if_open()
        else:
            self._maybe_partial()

    def _maybe_partial(self) -> None:
        """Emit part of the current line without waiting for its newline."""
        if not self._pending:
            return
        if not self._line_open and self._is_fence_candidate(self._pending):
            # Hold until the line is complete so an opening fence is never
            # printed as prose first.
            return
        if self._in_fence:
            if not self._line_open:
                self._write(self._style(_FRAME_PREFIX, DIM))
                self._col = len(_FRAME_PREFIX)
                self._line_open = True
            self._write(self._pending)
            self._col += len(self._pending)
            self._line_open = True
            self._pending = ""
            return
        self._write_wrapped(self._pending)
        self._line_open = True
        self._pending = ""

    def _emit_line(self, line: str) -> None:
        if self._in_fence:
            if _FENCE_RE.match(line):
                self._newline_if_open()
                self._write(self._style("  ╰" + _FRAME_RULE, DIM) + "\n")
                self._in_fence = False
            else:
                if self._line_open:
                    if line:
                        self._write_wrapped(line)
                else:
                    self._write(self._style(_FRAME_PREFIX, DIM))
                    self._col = len(_FRAME_PREFIX)
                    if line:
                        self._write(line)
                        self._col += len(line)
                    self._line_open = True
                self._write("\n")
                self._line_open = False
                self._col = 0
            return

        match = _FENCE_RE.match(line)
        if match and not self._line_open:
            self._fence_lang = match.group(2).strip()
            header = "  ╭" + _FRAME_RULE
            if self._fence_lang:
                header += f" {self._fence_lang}"
            self._write(self._style(header, DIM) + "\n")
            self._in_fence = True
            self._line_open = False
            self._col = 0
            return

        if self._line_open:
            if line:
                self._write_wrapped(line)
        else:
            self._write_wrapped(line)
            self._line_open = True
        self._write("\n")
        self._line_open = False
        self._col = 0

    def _write_wrapped(self, text: str) -> None:
        if not text:
            return
        if self.width <= 0:
            self._write(text)
            self._col += len(text)
            self.wrote_anything = True
            return
        remaining = text
        while remaining:
            room = self.width - self._col
            if room <= 0:
                self._write("\n")
                self._col = 0
                room = self.width
            if len(remaining) <= room:
                self._write(remaining)
                self._col += len(remaining)
                self.wrote_anything = True
                return
            cut = remaining.rfind(" ", 0, room + 1)
            if cut <= 0:
                cut = room
                self._write(remaining[:cut])
                self._col += cut
                remaining = remaining[cut:]
            else:
                self._write(remaining[:cut])
                self._col += cut
                remaining = remaining[cut + 1 :]
            self._write("\n")
            self._col = 0
            self.wrote_anything = True

    def _newline_if_open(self) -> None:
        if self._line_open:
            self._write("\n")
            self._line_open = False
            self._col = 0

    @staticmethod
    def _is_fence_candidate(text: str) -> bool:
        """True while this line could still become a fenced-code delimiter."""
        stripped = text.lstrip(" ")
        if len(text) - len(stripped) > 3:
            return False
        if not stripped:
            return True
        char = stripped[0]
        if char not in "`~":
            return False
        return all(part == char for part in stripped[:3])

    # -- non-text events ---------------------------------------------------

    def _chip(
        self,
        marker: str,
        name: Any,
        detail: Any,
        *,
        meta: str = "",
        error: bool = False,
    ) -> None:
        self._finish_text_line()
        self._flush_reasoning()
        label = _one_line(name) or "unknown"
        line = f"  {marker} {label}"
        if meta:
            line += f"  {meta}"
        body = _one_line(detail)
        if body:
            line += f"  {body}"
        colour = RED if error else CYAN
        self._write(self._style(self._fit(line), colour) + "\n")

    def _tool_call(self, event: dict[str, Any]) -> None:
        """One line as a tool *starts*, so the turn never looks stuck."""
        name = _one_line(event.get("tool")) or "unknown"
        self._tool_started.setdefault(name, []).append(self._clock())
        args = _clip(_one_line(event.get("input")), TOOL_TEXT_LIMIT)
        self._chip("→", name, args)

    def _tool_result(self, event: dict[str, Any]) -> None:
        """The matching completion line: how long it took and whether it worked."""
        name = _one_line(event.get("tool")) or "unknown"
        starts = self._tool_started.get(name) or []
        started = starts.pop(0) if starts else None
        ok = _tool_ok(event)
        timing = ""
        if started is not None:
            timing = f"{max(0.0, self._clock() - started):.1f}s · "
        output = _clip(_one_line(event.get("output")), TOOL_TEXT_LIMIT)
        self._chip(
            "←",
            name,
            output,
            meta=timing + ("ok" if ok else "error"),
            error=not ok,
        )

    def _error_line(self, text: str) -> None:
        self._finish_text_line()
        self._flush_reasoning()
        self._write(self._style("error: " + _one_line(text), RED) + "\n")

    def _delegated(self, event: dict[str, Any]) -> None:
        self._finish_text_line()
        self._flush_reasoning()
        headline = _one_line(
            event.get("headline")
            or event.get("summary")
            or event.get("title")
            or event.get("body")
            or event.get("text")
            or "(background update)"
        )
        self._write(self._style("[delegated work] ", MAGENTA) + self._fit(headline) + "\n")
        body = event.get("body") or event.get("details")
        if isinstance(body, str) and body.strip() and _one_line(body) != headline:
            for line in body.splitlines():
                text = "  " + line
                self._write(self._style(self._fit(text), DIM) + "\n")

    def _interaction_result(self, event: dict[str, Any]) -> None:
        self._finish_text_line()
        self._flush_reasoning()
        if event.get("type") == "tool_approval_result":
            decision = _one_line(event.get("decision")) or "deny"
            tool = _one_line(event.get("tool")) or "tool"
            self._write(self._style(f"  ↳ {tool}: {decision}", DIM) + "\n")
        else:
            answered = event.get("answered")
            text = "answer recorded" if answered else "not answered"
            self._write(self._style(f"  ↳ {text}", DIM) + "\n")

    def _turn_finished(self, event: dict[str, Any]) -> None:
        status = str(event.get("status") or "")
        if not status or status == "completed":
            return
        self._finish_text_line()
        self._flush_reasoning()
        notes = {
            "cancelled": "Stopped.",
            "interrupted": "Turn interrupted; the reply may be partial.",
            "failed": "Turn failed.",
        }
        note = notes.get(status, f"Turn {status}.")
        self._write(self._style(note, YELLOW) + "\n")

    # -- internals ---------------------------------------------------------

    def _finish_text_line(self) -> None:
        if self._pending or self._line_open:
            self._drain(full=True)

    def _reasoning_summary(self) -> str:
        """The whole reasoning block as one line, clipped to the terminal."""
        text = " ".join(self._reasoning.split())
        if self.width > 0:
            room = max(10, self.width - len("thinking: "))
            return _clip(text, room)
        return text

    def _paint_reasoning(self) -> None:
        """Repaint the one-line reasoning block in place, as deltas arrive."""
        summary = self._reasoning_summary()
        if not summary:
            return
        self._finish_text_line()
        with self._lock:
            self._write(CLEAR_LINE + self._style("thinking: " + summary, DIM))
        self._reasoning_live = True

    def _flush_reasoning(self) -> None:
        if not self._reasoning:
            if self._reasoning_live:
                self._write("\n")
                self._reasoning_live = False
                self._col = 0
            return
        summary = self._reasoning_summary()
        self._reasoning = ""
        if self._reasoning_live:
            # The in-place line already shows exactly this text; it only needs
            # to stop being the live line.
            self._write("\n")
            self._reasoning_live = False
            self._col = 0
            return
        if not summary:
            return
        self._newline_if_open()
        self._write(self._style("thinking: " + summary, DIM) + "\n")
        self._col = 0

    def _fit(self, text: str) -> str:
        if self.width > 1 and len(text) > self.width:
            return text[: self.width - 1] + "…"
        return text

    def _style(self, text: str, code: str) -> str:
        return f"{code}{text}{RESET}" if self.color else text

    def _write(self, text: str) -> None:
        with self._lock:
            self.stream.write(text)
            try:
                self.stream.flush()
            except (AttributeError, ValueError):
                pass
