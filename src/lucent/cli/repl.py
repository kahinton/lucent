"""The interactive ``lucent-cli chat`` loop.

This module owns the conversation session, not the wire: it consumes decoded
events from a transport that exposes ``submit_turn`` and ``resume_turn``,
renders them through :mod:`lucent.cli.render`, and keeps the prompt alive.

Two contracts shape the loop:

* **Resume on the last id actually received.** The server's per-turn cursor is
  dense but the viewer suppresses ``usage`` rows, so the ``id:`` values a client
  sees can have holes. A hole is normal. A reconnect must send the last ``id:``
  it really got (the server prefers the ``Last-Event-ID`` header), never
  ``last + 1`` and never a value inferred from a row count.
* **A viewer detach is not a turn cancel.** Ctrl-C explicitly calls the cancel
  endpoint so the turn stops; losing the socket only ends this viewer, and the
  loop resumes it.
* **The first thing on screen is a header.** An interactive run opens with the
  entry banner — host, identity, agent/model, and which session this is — so a
  bare invocation never leaves the user at an unlabelled cursor. It is
  display-only, and is suppressed entirely for a pipe or ``--json``.

Slash commands are handled here and never become a user message. Interaction
prompts (tool approval, clarifying questions) are answered here too, on stdin;
a closed stdin denies rather than silently approving or hanging.

Input has two layers. On a terminal, with ``prompt_toolkit`` available and no
programmatic ``input_fn``, :mod:`lucent.cli.prompt` supplies the menu, the
live agent/model toolbar and history search. Everywhere else — ``--json``, a
pipe, an embedded caller — the readline loop below runs byte-for-byte as it
always has, which is what keeps a machine-readable stream free of escapes.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from lucent.cli.client import ApiConnectionError, ApiError
from lucent.cli.errors import CliError
from lucent.cli.local_tools import local_list_directory
from lucent.cli.render import BannerInfo, Renderer, short_session_id, write_json_event

#: How many times a dropped stream is re-attached before the turn is given up.
DEFAULT_MAX_RESUMES = 3

#: Statuses that mean the turn ended (the viewer can stop reading).
_TERMINAL_EVENT_TYPES = frozenset({"turn_finished", "done"})

#: Events that carry only transport/session state and paint nothing. The
#: activity line keeps running through them: the person is still waiting.
_TRANSPORT_EVENT_TYPES = frozenset({"session", "usage"})

#: Events that stop the turn until this client answers them. A local tool
#: execution rides the same interaction channel as an approval; the difference
#: is that its answer is posted to the tool-result route, not ``/resolve``.
_INTERACTION_EVENT_TYPES = frozenset(
    {"tool_approval_request", "user_question", "tool_execution_request"}
)

@dataclass(frozen=True)
class SlashCommand:
    """One local command, as both the dispatcher and ``/help`` know it.

    ``usage`` is the form a person types (argument included), ``summary`` is
    the one line ``/help`` prints beside it, and ``picker`` names the noun a
    bare invocation offers a menu for — ``None`` when there is no menu.
    """

    name: str
    usage: str
    summary: str
    picker: str | None = None


#: Every local command, in the order ``/help`` lists them. This is the single
#: authority: :data:`HELP_COMMANDS` is derived from it, ``/help`` is rendered
#: from it, and the banner's affordance line names the help command by looking
#: it up here. A command that is not in this table is not dispatched.
COMMAND_TABLE: tuple[SlashCommand, ...] = (
    SlashCommand("/help", "/help", "show this help"),
    SlashCommand("/agent", "/agent [name]", "show or set the agent for this session", "agent"),
    SlashCommand("/model", "/model [name]", "show or set the model for this session", "model"),
    SlashCommand(
        "/reasoning",
        "/reasoning [level]",
        "show or set the reasoning effort for this session",
        "reasoning",
    ),
    SlashCommand(
        "/approval",
        "/approval [mode]",
        "show or set the tool approval mode for this session",
        "approval",
    ),
    SlashCommand("/session", "/session [id|new]", "show, attach to, or start a session", "session"),
    SlashCommand("/browse", "/browse", "open a live section above the prompt"),
    SlashCommand("/clear", "/clear", "clear the screen"),
    SlashCommand("/quit", "/quit", "exit"),
)

#: The commands handled locally, by name. ``prompt.SLASH_COMMANDS`` (the
#: completion menu) is kept equal to this set by a test.
HELP_COMMANDS = frozenset(command.name for command in COMMAND_TABLE)

#: The command whose output lists the rest; named once so the banner hint and
#: the dispatcher cannot point at different commands. The table is ordered
#: help-first for exactly this reason.
HELP_COMMAND = COMMAND_TABLE[0].name

#: The candidate list each picker noun is loaded from.
_PICKER_SOURCES = {
    "agent": "agents",
    "model": "models",
    "reasoning": "reasoning",
    "approval": "approval",
    "session": "sessions",
}

#: Commands whose bare form opens a picker: command -> (loader key, noun).
PICKER_COMMANDS = {
    command.name: (_PICKER_SOURCES[str(command.picker)], str(command.picker))
    for command in COMMAND_TABLE
    if command.picker
}


def help_text() -> str:
    """The ``/help`` body: every local command, its form, and its one-liner.

    Rendered from :data:`COMMAND_TABLE` rather than written out by hand, so a
    command cannot be dispatched while missing from the help. The picker note
    is generated from the same rows that name a picker.
    """
    width = max(len(command.usage) for command in COMMAND_TABLE)
    lines = ["Local commands (never sent to the model):"]
    for command in COMMAND_TABLE:
        lines.append(f"  {command.usage:<{width}}  {command.summary}")
    pickers = [command.name for command in COMMAND_TABLE if command.picker]
    if pickers:
        lines.append(
            f"A bare {', '.join(pickers)} opens a picker: arrow keys choose, "
            "Enter selects, Escape cancels."
        )
    lines.append("Tab completes a command or its first argument.")
    lines.append('Multi-line input: end a line with \\ or open a """ block.')
    return "\n".join(lines)


def banner_affordance() -> str:
    """The hint line under the entry banner, naming the help command.

    Built from :data:`COMMAND_TABLE` (through :data:`HELP_COMMAND`) instead of
    being a hand-written literal, so renaming a command cannot leave the
    banner advertising one that no longer exists.
    """
    return (
        f"{HELP_COMMAND} for commands · Tab completes · Ctrl-D to exit · "
        '\\ or """ for multi-line'
    )


# ---------------------------------------------------------------------------
# Live state line
# ---------------------------------------------------------------------------

#: How often the toolbar re-reads the section summary, and how long after a
#: turn it is refreshed. The prompt repaints on the same beat; a status line
#: does not need to be fresher than this, and seven reads on every keystroke
#: would be a poller behind the cursor.
CHROME_REFRESH_SECONDS = 15.0


class _GetAdapter:
    """Give the chat transport the read-only ``get`` the shared readers call.

    ``_gather_background`` and the panes are written against
    :meth:`ApiClient.get`; the chat REPL holds a :class:`ChatApi`, whose
    generic ``_request`` is the *same* httpx client and connection pool. This
    adapter adds no client, no pool and no timeout policy — only the one
    method the reused reader needs.
    """

    def __init__(self, api: Any) -> None:
        self._api = api

    def get(self, path: str, *, params: Any = None) -> Any:
        return self._api._request("GET", path, params=params)


def _chrome_reader(api: Any) -> Any:
    """*api* itself when it already exposes ``get``, else the adapter."""
    return api if callable(getattr(api, "get", None)) else _GetAdapter(api)


def _collect_chrome_counts(api: Any) -> Any:
    """The five live counts, from the endpoints the browse panes already read.

    No new wire shape is invented here:

    * the scheduler, queue and proposal counts come from
      :func:`~lucent.cli.commands.activity._gather_background`, the same call
      the Activity pane and ``lucent-cli activity`` make;
    * ``running`` is that pane's own event fold (the only cli-scoped read that
      names running tasks);
    * ``handoffs`` is ``total_count`` from the same page the pane's NEEDS YOU
      section reads — never ``len(items)``, which is a page size;
    * ``needs`` is the requests parked at the approval gate, which the pane's
      NEEDS YOU section counts from the queue scan. It is not a sum of the
      other fields: handoffs and proposals have their own fields, so one item
      is never counted twice.

    Every source fails independently; a failure leaves its field unset, which
    the toolbar renders as ``?``, and never raises out of here.
    """
    from lucent.cli.commands.activity import (
        _as_int,
        _background_payload,
        _gather_background,
    )
    from lucent.cli.panes.activity import (
        EVENTS_LIMIT,
        EVENTS_PATH,
        HANDOFFS_LIMIT,
        HANDOFFS_PATH,
        _running_tasks,
    )
    from lucent.cli.prompt import COUNT_NOT_EXPOSED, ChromeCounts

    reader = _chrome_reader(api)

    try:
        background_raw = _gather_background(reader)
    except Exception:  # noqa: BLE001 — the helper already contains per-endpoint
        background_raw = {}
    background = _background_payload(background_raw) or {}

    running: int | None = None
    try:
        events = reader.get(EVENTS_PATH, params={"limit": EVENTS_LIMIT})
    except Exception:  # noqa: BLE001 — one failed field, not a failed line
        events = None
    if isinstance(events, list):
        running = len(
            _running_tasks(
                [dict(item) for item in events if isinstance(item, Mapping)]
            )
        )

    handoffs: int | None = None
    try:
        handoff_page = reader.get(
            HANDOFFS_PATH, params={"status": "open", "limit": HANDOFFS_LIMIT}
        )
    except Exception:  # noqa: BLE001 — one failed field, not a failed line
        handoff_page = None
    if isinstance(handoff_page, Mapping):
        # ``total_count`` is the authoritative backlog size; a payload without
        # it is a shape failure, never a zero.
        total = handoff_page.get("total_count")
        if isinstance(total, int) and not isinstance(total, bool):
            handoffs = total

    proposals: int | None = None
    proposals_payload = background.get("proposals")
    if isinstance(proposals_payload, Mapping):
        proposals = _as_int(proposals_payload.get("total"))

    schedules: int | None = None
    scheduler = background.get("scheduler")
    if isinstance(scheduler, Mapping):
        schedules = _as_int(scheduler.get("active"))

    approvals: int | None = None
    truncated = False
    backlog = background.get("backlog")
    if isinstance(backlog, Mapping):
        raw_approvals = backlog.get("pending_request_approvals")
        if raw_approvals is not None:
            approvals = _as_int(raw_approvals)
        truncated = bool(backlog.get("approvals_truncated"))

    # The approval count is a scan of queued rows: no cli-scoped route exposes
    # the server's own gate count, so the line states the pane's caveat rather
    # than passing the scan off as a total. A truncated scan is a lower bound.
    lower: set[str] = set()
    note = "" if approvals is None else COUNT_NOT_EXPOSED
    if approvals is not None and truncated:
        lower.add("needs")

    return ChromeCounts(
        running=running,
        needs=approvals,
        handoffs=handoffs,
        proposals=proposals,
        schedules=schedules,
        lower_bound=frozenset(lower),
        needs_note=note,
    )


class StreamInterruptedError(ApiConnectionError):
    """The SSE connection ended before the turn reached a terminal frame."""

    code = "stream_interrupted"


class TurnInProgressError(ApiError):
    """HTTP 409: another turn is already running for this session."""

    code = "turn_in_progress"


class TurnStream:
    """Consume one submitted turn, re-attaching after a dropped connection.

    ``api`` must provide two methods::

        submit_turn(*, session_id, text, model=None, agent_id=None,
                    tool_approval_mode=None, reasoning_effort=None)
            -> Iterable[tuple[dict, int | None]]
        resume_turn(*, session_id, turn_id, last_event_id=None)
            -> Iterable[tuple[dict, int | None]]

    Both yield ``(payload, id)`` where ``id`` is the SSE ``id:`` value, or
    ``None`` for frames the server sends without one (handshake, synthesized
    message, terminal marker).
    """

    def __init__(
        self,
        api: Any,
        *,
        session_id: str,
        text: str,
        model: str | None = None,
        agent_id: str | None = None,
        tool_approval_mode: str | None = None,
        reasoning_effort: str | None = None,
        max_resumes: int = DEFAULT_MAX_RESUMES,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api = api
        self.session_id = session_id
        self.text = text
        self.model = model
        self.agent_id = agent_id
        self.tool_approval_mode = tool_approval_mode
        self.reasoning_effort = reasoning_effort
        self.max_resumes = max(0, int(max_resumes))
        self._sleep = sleep

        self.turn_id: str | None = None
        self.last_event_id: int | None = None
        self.resume_count = 0
        self.terminal = False

    def events(self) -> Iterator[tuple[dict[str, Any], int | None]]:
        source = self.api.submit_turn(
            session_id=self.session_id,
            text=self.text,
            model=self.model,
            agent_id=self.agent_id,
            tool_approval_mode=self.tool_approval_mode,
            reasoning_effort=self.reasoning_effort,
        )
        while True:
            try:
                for payload, seq in source:
                    if seq is not None:
                        # The cursor is what was actually received, holes and
                        # all. A gap is the skipped ``usage`` row, not loss.
                        self.last_event_id = int(seq)
                    event_type = str(payload.get("type") or "")
                    if event_type == "session":
                        turn_id = payload.get("turn_id")
                        if turn_id:
                            self.turn_id = str(turn_id)
                    yield payload, seq
                    if event_type == "turn_finished":
                        self.terminal = True
                    elif event_type == "done":
                        self.terminal = True
                        return
                # The server closed the response. If it never told us the turn
                # was over, treat that as a dropped viewer and re-attach.
                if self.terminal or self.turn_id is None:
                    return
            except StreamInterruptedError:
                if self.terminal:
                    # The turn already reached ``turn_finished``; only the
                    # trailing ``done`` marker was lost. That is not a failure.
                    return
                if self.turn_id is None:
                    raise
            if self.resume_count >= self.max_resumes:
                if self.terminal:
                    return
                raise StreamInterruptedError(
                    "The connection to the turn was lost and could not be "
                    f"re-established after {self.max_resumes} attempts."
                )
            self.resume_count += 1
            self._sleep(min(0.25 * self.resume_count, 1.0))
            source = self.api.resume_turn(
                session_id=self.session_id,
                turn_id=self.turn_id,
                last_event_id=self.last_event_id,
            )


class Repl:
    """One conversation's interactive read-eval-print loop."""

    #: Normal input: a message goes to the model.
    PROMPT = "lucent> "
    #: Multi-line continuation: this line joins the previous one.
    CONTINUATION_PROMPT = "  ...> "
    #: Slash-command input: handled locally, never sent to the model.
    COMMAND_PROMPT = "lucent/> "

    def __init__(
        self,
        *,
        api: Any,
        session_id: str,
        renderer: Renderer,
        out: TextIO | None = None,
        err: TextIO | None = None,
        input_fn: Callable[[], str] | None = None,
        interactive: bool | None = None,
        json_mode: bool = False,
        model: str | None = None,
        agent: str | None = None,
        tool_approval_mode: str | None = None,
        reasoning_effort: str | None = None,
        local_root: str | None = None,
        approval_modes: Sequence[str] | None = None,
        reasoning_loader: Callable[[str | None], Sequence[str]] | None = None,
        settings_writer: Callable[[str, str], None] | None = None,
        store: Any = None,
        history_path: Path | None = None,
        enable_history: bool = True,
        banner: BannerInfo | None = None,
        completion_sources: Mapping[str, Sequence[str]] | None = None,
        candidate_loader: Callable[[str], Sequence[tuple[str, str]]] | None = None,
        section_loader: Callable[[], Sequence[Any]] | None = None,
    ) -> None:
        self.api = api
        self.session_id = session_id
        self.renderer = renderer
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self.json_mode = bool(json_mode)
        self.model = model
        self.agent = agent
        self.tool_approval_mode = tool_approval_mode
        self.reasoning_effort = reasoning_effort
        #: The only directory client-executed tools may read on this machine.
        #: ``None`` means no grant: a local tool request is answered with an
        #: explicit "unavailable" result rather than run against cwd.
        self.local_root = local_root
        #: The modes the server accepts. There is no endpoint that advertises
        #: them, so the command passes the server's own tuple; the fallback
        #: keeps a directly constructed Repl usable in tests.
        self.approval_modes = tuple(
            str(mode) for mode in (approval_modes or ("auto", "ask", "autopilot"))
        )
        #: Allowed reasoning levels for the current model, from the wire. The
        #: REPL never invents levels: a model that reports none gets none.
        self.reasoning_loader = reasoning_loader
        #: Persists a chosen setting as a profile default for the next launch.
        self.settings_writer = settings_writer
        self.store = store
        self.history_path = history_path
        self.enable_history = enable_history
        self.banner = banner
        # Candidate completions per argument, keyed ``agents``/``models``/
        # ``sessions``. Supplied by the command, which is the only layer
        # allowed to talk to the wire; the prompt module never fetches them.
        self.completion_sources = {
            str(key): tuple(str(item) for item in (values or ()))
            for key, values in (completion_sources or {}).items()
        }
        # The picker's data source, supplied by the command: the REPL never
        # talks to a new wire endpoint itself. Called once per list per
        # session, on first use of that picker.
        self.candidate_loader = candidate_loader
        # The pane supplier for the inline Ctrl-S / ``/browse`` switcher.
        # ``None`` lets the prompt build the real registry when it opens; tests
        # and embedded callers can pass panes instead.
        self.section_loader = section_loader
        self._pick_cache: dict[str, tuple[tuple[str, str], ...]] = {}
        self._candidate_cls: Any = None

        if interactive is None:
            try:
                interactive = bool(sys.stdin.isatty())
            except (AttributeError, ValueError):
                interactive = False
        self.interactive = bool(interactive) and not self.json_mode
        # An explicit ``input_fn`` means the caller owns input: tests and
        # embedded runs must never have a menu opened on their behalf.
        self._explicit_input = input_fn is not None
        self._input_fn = input_fn or input
        self._readline: Any = None
        self._input_session: Any = None
        self._prompt_state_cls: Any = None
        self.last_status: str | None = None
        self.turn_id: str | None = None

    # -- entry points ------------------------------------------------------

    def run(self) -> int:
        """Interactive (or piped) conversation until EOF or ``/quit``."""
        self._setup_input()
        self._print_banner()
        try:
            while True:
                try:
                    line = self._read_line(self._prompt())
                except EOFError:
                    if self.interactive:
                        self._write_out("\n")
                    return 0
                except KeyboardInterrupt:
                    if self.interactive:
                        self._write_out("^C\n")
                    continue

                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("/"):
                    self._echo_command(stripped)
                    if self._slash_command(stripped) == "quit":
                        return 0
                    continue
                message = self._read_message(line)
                if not message:
                    continue
                outcome = self._run_turn(message)
                if outcome == "cancelled":
                    continue
        finally:
            self._stop_chrome()
            self._save_history()

    def run_once(self, text: str) -> int:
        """Send one message, then return an exit code."""
        try:
            outcome = self._run_turn(text, oneshot=True)
        except KeyboardInterrupt:
            outcome = "cancelled"
        if outcome == "cancelled":
            return 130
        if self.last_status == "failed":
            return 1
        if outcome == "error":
            return 1
        return 0

    # -- a turn ------------------------------------------------------------

    def _run_turn(self, text: str, *, oneshot: bool = False) -> str:
        self.last_status = None
        self.turn_id = None
        stream = TurnStream(
            self.api,
            session_id=self.session_id,
            text=text,
            model=self.model,
            agent_id=self.agent,
            tool_approval_mode=self.tool_approval_mode,
            reasoning_effort=self.reasoning_effort,
        )
        started_at = time.monotonic()
        started = False
        outcome = "ok"
        self._start_waiting()
        try:
            for event, seq in stream.events():
                started = True
                event_type = str(event.get("type") or "")
                if event_type not in _TRANSPORT_EVENT_TYPES:
                    # Output begins: the activity line must be gone before the
                    # first real byte lands on the same line.
                    self.renderer.stop_waiting()
                if event_type == "session":
                    turn_id = event.get("turn_id")
                    if turn_id:
                        self.turn_id = str(turn_id)
                if self.json_mode:
                    write_json_event(self.out, event, seq)
                    if event_type in _INTERACTION_EVENT_TYPES:
                        # A machine stream never prompts. The interaction still
                        # gets an explicit deny/unanswered answer so the turn
                        # cannot hang waiting for a person who is not there.
                        self._answer_interaction(event)
                elif event_type in _INTERACTION_EVENT_TYPES:
                    if event_type != "tool_execution_request":
                        # A local tool prints its own card (tool, path, root);
                        # the approval card would describe it as a question.
                        self.renderer.interaction_card(event)
                    self._answer_interaction(event)
                else:
                    self.renderer.handle(event, seq)
                if event_type == "turn_finished":
                    self.last_status = str(event.get("status") or "")
                if event_type == "done":
                    break
            return "ok"
        except KeyboardInterrupt:
            outcome = "cancelled"
            self.renderer.stop_waiting()
            self._cancel_turn()
            if self.json_mode:
                write_json_event(
                    self.out,
                    {"type": "client_cancelled", "turn_id": self.turn_id},
                    None,
                )
            else:
                self.renderer.note("Cancelled.")
            return "cancelled"
        except TurnInProgressError:
            outcome = "error"
            self._report_error("A turn is already running for this session.")
            return "error"
        except StreamInterruptedError as exc:
            outcome = "error"
            self._report_error(str(exc))
            return "error"
        except CliError as exc:
            outcome = "error"
            self._report_error(str(exc))
            return "error"
        finally:
            self.renderer.stop_waiting()
            self.renderer.finish()
            if started and not self.json_mode:
                # A rejected submit never started a turn, so it gets no footer.
                self.renderer.turn_footer(
                    time.monotonic() - started_at,
                    outcome=outcome,
                    status=self.last_status,
                    oneshot=oneshot,
                )
            # The turn moved the counts the state line reports.
            self._refresh_chrome()

    def _start_waiting(self) -> None:
        """Show activity while the turn is submitted and before its output."""
        if self.json_mode:
            # One JSON object per line, and nothing else.
            return
        self.renderer.start_waiting()

    def _cancel_turn(self) -> None:
        if not self.turn_id:
            return
        try:
            self.api.cancel_turn(self.turn_id)
        except CliError:
            # The turn may have finished between Ctrl-C and the request. The
            # session is still usable; the user already knows it stopped.
            pass

    # -- interaction prompts ----------------------------------------------

    def _answer_interaction(self, event: dict[str, Any]) -> None:
        if event.get("type") == "tool_execution_request":
            self._answer_tool_execution(event)
            return
        request_id = str(event.get("request_id") or "")
        if not request_id:
            return
        if self.json_mode:
            # A machine-readable stream is not a prompt surface; never block
            # and never approve on the user's behalf.
            self._resolve_interaction(
                request_id, event, decision="deny", answers=[]
            )
            return

        try:
            if event.get("type") == "tool_approval_request":
                decision, remember = self._prompt_approval(event)
                self._resolve_interaction(
                    request_id,
                    event,
                    decision=decision,
                    remember=remember,
                )
            else:
                answers = self._prompt_questions(event)
                self._resolve_interaction(request_id, event, answers=answers)
        except EOFError:
            self.renderer.note("No input available; denying.")
            self._resolve_interaction(
                request_id, event, decision="deny", answers=[]
            )
        except KeyboardInterrupt:
            self.renderer.note("Denied.")
            self._resolve_interaction(
                request_id, event, decision="deny", answers=[]
            )

    # -- client-executed local tools ---------------------------------------

    def _answer_tool_execution(self, event: dict[str, Any]) -> None:
        """Run (or refuse) a tool the server asked this machine to execute.

        The answer always goes to the tool-result route, never ``/resolve``.

        Nothing here may raise or block indefinitely: every path posts exactly
        one result, so the turn continues with either a listing or a reason.
        """
        # Authoritative: request_id/input from src/lucent/llm/tool_approval.py pending.public().
        request_id = str(event.get("request_id") or "")
        if not request_id:
            return
        tool = str(event.get("tool") or "")
        tool_input = event.get("input")
        if not isinstance(tool_input, Mapping):
            tool_input = {}
        requested_path = str(tool_input.get("path") or ".")

        if not self.interactive:
            # --json and piped runs have nobody to approve anything. The model
            # is told explicitly rather than left to a timed-out wait.
            self._post_tool_result(
                request_id,
                "ERROR: no interactive client to approve this",
            )
            return

        root = self.local_root
        if not root:
            # No grant means the tool is unavailable on this client. Say so
            # before prompting: there is nothing to approve.
            self._post_tool_result(
                request_id,
                "ERROR: no local root granted; local tools are unavailable on this client",
            )
            return

        self._write_out(f"Local tool: {tool or 'unknown'}\n")
        self._write_out(f"  path: {requested_path}\n")
        self._write_out(f"  root: {root}  (your machine)\n")
        try:
            answer = self._read_line("Allow? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            self._post_tool_result(request_id, "ERROR: refused by user")
            return
        if answer.strip().lower() not in ("y", "yes"):
            self._post_tool_result(request_id, "ERROR: refused by user")
            return
        if tool != "local_list_directory":
            self._post_tool_result(
                request_id, f"ERROR: unsupported local tool {tool!r}"
            )
            return
        # The confinement decision is this client's. A refusal is returned
        # as the result, so the model learns why it was denied.
        self._post_tool_result(
            request_id, local_list_directory(requested_path, root)
        )

    def _post_tool_result(self, interaction_id: str, result: str) -> None:
        """Deliver one local tool result to the turn waiting for it."""
        path = (
            f"/api/chat/interactions/{quote(str(interaction_id), safe='')}"
            "/tool-result"
        )
        sender = getattr(self.api, "_request", None) or getattr(
            self.api, "request", None
        )
        if sender is None:  # pragma: no cover - every real transport has one
            self._report_error(
                "The local tool result could not be delivered: the transport "
                "has no POST method."
            )
            return
        try:
            sender("POST", path, json={"result": result})
        except CliError as exc:
            self._report_error(
                f"The local tool result could not be delivered: {exc}"
            )

    def _prompt_approval(self, event: dict[str, Any]) -> tuple[str, bool]:
        tool = str(event.get("tool") or "this tool")
        answer = self._read_line(f"Allow {tool}? [y/N/always] ")
        choice = answer.strip().lower()
        if choice in ("y", "yes"):
            return "approve", False
        if choice in ("a", "always"):
            return "approve", True
        return "deny", False

    def _prompt_questions(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        questions = event.get("questions")
        if not isinstance(questions, list) or not questions:
            questions = [event]
        answers: list[dict[str, Any]] = []
        for index, question in enumerate(questions, 1):
            if not isinstance(question, dict):
                answers.append({"answer": "", "choice": None})
                continue
            label = f"Q{index}> " if len(questions) > 1 else "answer> "
            text = self._read_line(label)
            text = text.strip()
            answers.append(self._question_answer(question, text))
        return answers

    @staticmethod
    def _question_answer(question: dict[str, Any], text: str) -> dict[str, Any]:
        if not text:
            return {"answer": "", "choice": None}
        choices = question.get("choices") or []
        if choices and text.isdigit():
            position = int(text) - 1
            if 0 <= position < len(choices):
                choice = choices[position]
                label = (
                    choice.get("label")
                    if isinstance(choice, dict)
                    else str(choice)
                )
                label = str(label or "")
                return {"answer": label, "choice": label}
        return {"answer": text, "choice": None}

    def _resolve_interaction(
        self,
        request_id: str,
        event: dict[str, Any],
        *,
        decision: str | None = None,
        remember: bool = False,
        answers: list[dict[str, Any]] | None = None,
    ) -> None:
        try:
            if event.get("type") == "tool_approval_request":
                self.api.resolve_interaction(
                    request_id,
                    session_id=self.session_id,
                    decision=decision or "deny",
                    remember=remember,
                    note="",
                )
            else:
                self.api.resolve_interaction(
                    request_id,
                    session_id=self.session_id,
                    answers=answers or [],
                )
        except CliError as exc:
            # ``note`` is terminal text; a --json run must stay one JSON
            # object per line, so route the failure through the error channel.
            self._report_error(f"The answer could not be delivered: {exc}")

    # -- slash commands ----------------------------------------------------

    def _slash_command(self, line: str) -> str | None:
        parts = line.split(maxsplit=1)
        command = parts[0].lower()
        argument = parts[1].strip() if len(parts) > 1 else ""
        if command == "/quit":
            return "quit"
        if command == HELP_COMMAND:
            self._notice(help_text())
            return None
        if command == "/clear":
            if self.renderer.interactive and not self.json_mode:
                # Cursor manipulation is reserved for a real terminal.
                self.out.write("\x1b[2J\x1b[H")
                self.out.flush()
            return None
        if command == "/model":
            if argument:
                self.model = argument
                self._refresh_status()
                self._notice(f"model: {argument}")
            elif not self._pick(command):
                self._notice(f"model: {self.model or '(profile default)'}")
            return None
        if command == "/reasoning":
            if argument:
                self._set_reasoning(argument)
            elif not self._pick(command):
                self._notice(f"reasoning: {self.reasoning_effort or '(default)'}")
            return None
        if command == "/approval":
            if argument:
                self._set_approval(argument)
            elif not self._pick(command):
                self._notice(f"approval: {self.tool_approval_mode or '(default)'}")
            return None
        if command == "/agent":
            if argument:
                self.agent = None if argument.lower() in ("none", "-", "default") else argument
                self._refresh_status()
                self._notice(f"agent: {self.agent or '(profile default)'}")
            elif not self._pick(command):
                self._notice(f"agent: {self.agent or '(profile default)'}")
            return None
        if command == "/session":
            if argument:
                self._session_command(argument)
            elif not self._pick(command):
                self._notice(f"session: {self.session_id}")
            return None
        if command == "/browse":
            self._browse()
            return None
        self._notice(
            f"Unknown command {command} — not sent to the model. Try /help."
        )
        return None

    def _session_command(self, argument: str) -> None:
        if not argument:
            self._notice(f"session: {self.session_id}")
            return
        try:
            if argument.lower() == "new":
                created = self.api.create_session(
                    model=self.model, agent_id=self.agent
                )
                session_id = _session_id_from(created)
                self._switch_session(session_id)
                self._notice(f"new session: {session_id}")
                return
            self.api.get_turn(argument)
            self._switch_session(argument)
            self._notice(f"session: {argument}")
        except CliError as exc:
            self._report_error(str(exc))

    def _switch_session(self, session_id: str) -> None:
        self.session_id = session_id
        self._refresh_status()
        if self.store is not None:
            try:
                self.store.save(session_id)
            except OSError as exc:
                self._report_error(f"Could not remember the session: {exc}")

    # -- pickers -----------------------------------------------------------

    def _pick(self, command: str) -> bool:
        """Open the picker for a bare *command*; say whether it handled it.

        ``False`` means there is no menu to show (no prompt session — a pipe,
        ``--json``, or a supplied ``input_fn``) and the caller should fall
        back to its one-line "current value" notice, exactly as before the
        picker existed.
        """
        if self._input_session is None or self._candidate_cls is None:
            return False
        if command == "/reasoning" and self.reasoning_loader is None:
            # Without a wire source there is no honest list to show; the
            # caller prints the current value instead.
            return False
        kind, noun = PICKER_COMMANDS[command]
        items = self._picker_candidates(kind, noun)
        if items is None:
            # The fetch failed and its one-line reason is already on screen.
            return True
        if not items:
            if kind == "reasoning":
                self._notice("no reasoning levels available for this model")
            else:
                self._notice(f"no {noun}s available")
            return True
        candidates = [
            self._candidate_cls(value=value, label=label)
            for value, label in items
        ]
        try:
            # The value already in force starts highlighted, so the arrow keys
            # begin where the session is. Older input doubles predate the
            # parameter, so it is passed only when there is something to
            # highlight.
            current = {
                "reasoning": self.reasoning_effort,
                "approval": self.tool_approval_mode,
            }.get(kind)
            highlight = {"current": current} if current else {}
            chosen = self._input_session.pick(
                command, candidates, message=self.COMMAND_PROMPT, **highlight
            )
        except (EOFError, KeyboardInterrupt):
            chosen = None
        except Exception as exc:  # noqa: BLE001 — a picker must never end the loop
            self._report_error(f"could not open the {noun} picker: {exc}")
            return True
        if not chosen:
            self._notice("cancelled.")
            return True
        self._apply_pick(kind, chosen)
        return True

    def _picker_candidates(
        self, kind: str, noun: str
    ) -> tuple[tuple[str, str], ...] | None:
        """The cached list for *kind*, or ``None`` after reporting a failure."""
        if kind == "reasoning":
            # Never cached: the allowed levels belong to the model in use, and
            # ``/model`` can change it between two invocations of the picker.
            levels = self._allowed_reasoning()
            if levels is None:
                return None
            return tuple((level, level) for level in levels)
        if kind == "approval":
            return tuple((mode, mode) for mode in self.approval_modes)
        cached = self._pick_cache.get(kind)
        if cached is not None:
            return cached
        if self.candidate_loader is not None:
            try:
                loaded = self.candidate_loader(kind)
            except Exception as exc:  # noqa: BLE001 — never raise out of the loop
                reason = str(exc).strip() or exc.__class__.__name__
                self._notice(f"could not list {noun}s: {reason}")
                return None
            pairs = tuple(
                (str(value), str(label or value)) for value, label in loaded
            )
        else:
            # No loader (a caller that drove Repl directly): the startup
            # completion lists are the only candidates known.
            pairs = tuple(
                (name, name) for name in self.completion_sources.get(kind, ())
            )
        self._pick_cache[kind] = pairs
        return pairs

    def _apply_pick(self, kind: str, chosen: str) -> None:
        """Apply a menu selection and state it in one line."""
        if kind == "agents":
            self.agent = (
                None
                if chosen.lower() in ("none", "-", "default", "(profile default)")
                else chosen
            )
            self._refresh_status()
            self._notice(f"agent -> {self.agent or '(profile default)'}")
            return
        if kind == "models":
            self.model = chosen
            self._refresh_status()
            self._notice(f"model -> {chosen}")
            return
        if kind == "reasoning":
            self._apply_reasoning(chosen)
            return
        if kind == "approval":
            self._apply_approval(chosen)
            return
        self._switch_session(chosen)
        self._notice(f"session -> {short_session_id(chosen)} (resumed)")

    # -- container ---------------------------------------------------------

    def _browse(self) -> None:
        """Open the inline section switcher, then return to this prompt.

        The switcher draws above the prompt and never takes the alternate
        screen, so the banner, every earlier turn and the section itself all
        stay in the transcript. Ctrl-S opens the same switcher from the
        prompt; the full-screen tabbed viewer remains available as
        ``lucent-cli browse``.

        Only a real prompt session may start it: a pipe or ``--json`` run has
        no screen to draw above, and says so instead of hanging.
        """
        if self._input_session is None or self.json_mode:
            self._notice("/browse needs an interactive terminal.")
            return
        opener = getattr(self._input_session, "open_sections", None)
        if not callable(opener):
            self._notice("/browse needs an interactive terminal.")
            return
        try:
            code = opener()
        except Exception as exc:  # noqa: BLE001 — a view must not end the REPL
            self._report_error(f"sections could not open: {exc}")
            return
        if code not in (0, None):
            self._notice(f"sections closed with status {code}.")

    # -- turn settings -----------------------------------------------------

    def _allowed_reasoning(self) -> tuple[str, ...] | None:
        """The server's levels for the current model, or ``None`` on failure."""
        if self.reasoning_loader is None:
            return None
        try:
            loaded = self.reasoning_loader(self.model)
        except Exception as exc:  # noqa: BLE001 — a fetch must not end the loop
            reason = str(exc).strip() or exc.__class__.__name__
            self._notice(f"could not list reasoning levels: {reason}")
            return None
        return tuple(str(level) for level in loaded)

    def _set_reasoning(self, value: str) -> None:
        """Validate a typed reasoning level, then apply it."""
        levels = self._allowed_reasoning()
        if levels is None and self.reasoning_loader is not None:
            # The fetch failed and its reason is already on screen. Leave the
            # session value alone rather than store something unverified.
            return
        if levels is not None and value not in levels:
            allowed = ", ".join(levels) if levels else "none for this model"
            self._notice(f"reasoning: unknown level {value!r} (allowed: {allowed})")
            return
        self._apply_reasoning(value)

    def _apply_reasoning(self, value: str) -> None:
        """Adopt a level (a picker selection is already known-good)."""
        self.reasoning_effort = value
        self._persist_setting("reasoning", value)
        self._refresh_status()
        self._notice(f"reasoning -> {value}")

    def _set_approval(self, value: str) -> None:
        """Validate a typed approval mode, then apply it."""
        mode = value.strip().lower()
        if mode not in self.approval_modes:
            self._notice(
                f"approval: unknown mode {value!r} "
                f"(allowed: {', '.join(self.approval_modes)})"
            )
            return
        self._apply_approval(mode)

    def _apply_approval(self, mode: str) -> None:
        """Adopt a mode (a picker selection is already known-good)."""
        self.tool_approval_mode = mode
        self._persist_setting("approval", mode)
        self._refresh_status()
        if mode == "autopilot":
            # Autonomy changes the safety posture, so it is stated outright
            # rather than reported as a quiet arrow like a model switch.
            self._notice(
                "approval -> autopilot — tools run without prompting, and a "
                "background completion may start the next turn on its own."
            )
            return
        self._notice(f"approval -> {mode}")

    def _persist_setting(self, kind: str, value: str) -> None:
        """Store *value* as the profile default for the next invocation."""
        if self.settings_writer is None:
            return
        try:
            self.settings_writer(kind, value)
        except Exception as exc:  # noqa: BLE001 — a write must not end the loop
            self._report_error(f"could not save the {kind} default: {exc}")

    # -- input -------------------------------------------------------------

    def _setup_input(self) -> None:
        """Choose the input layer: the prompt session, else readline.

        The readline path is not legacy: it is the one that must run under
        ``--json`` (one JSON object per line, no escape sequences), on a pipe,
        and for any caller that supplies ``input_fn``. Choosing it keeps
        every byte of that behaviour exactly as it was.
        """
        session = self._build_prompt_session()
        if session is None:
            self._setup_readline()
            return
        self._input_session = session

    def _build_prompt_session(self) -> Any:
        """Build the menu/toolbar prompt, or ``None`` to keep readline.

        ``lucent.cli.prompt`` imports ``prompt_toolkit`` at module scope and
        this package is discovered — and shipped inside the server image — as
        a whole, so the import happens here, inside the function that needs
        it, and a host without prompt_toolkit simply falls back.
        """
        if not (self.interactive and self.renderer.interactive):
            return None
        if self.json_mode or self._explicit_input:
            return None
        try:
            from lucent.cli.prompt import (
                CHROME_REFRESH_SECONDS,
                Candidate,
                PromptState,
                Status,
                build_session,
            )
        except ImportError:
            return None
        status = Status(
            agent=self.agent,
            model=self.model,
            session_id=self.session_id,
            reasoning=self.reasoning_effort,
            approval=self.tool_approval_mode,
            # The live section summary is a terminal affordance, and this is
            # the only branch that has a terminal: the readline path and
            # ``--json`` never reach here.
            state_line=True,
        )
        session = build_session(
            status=status,
            history_path=self.history_path if self.enable_history else None,
            agents=self.completion_sources.get("agents", ()),
            models=self.completion_sources.get("models", ()),
            reasoning=self.completion_sources.get("reasoning", ()),
            approval=self.completion_sources.get("approval", ()),
            sessions=self.completion_sources.get("sessions", ()),
            chrome=lambda: _collect_chrome_counts(self.api),
            chrome_seconds=CHROME_REFRESH_SECONDS,
            sections=self.section_loader,
        )
        if session is None:
            return None
        self._prompt_state_cls = PromptState
        self._candidate_cls = Candidate
        return session

    def _refresh_status(self) -> None:
        """Push the live identity and turn settings into the toolbar.

        Fields that were never set are omitted rather than sent as ``None``:
        the toolbar already omits an unset turn setting, and a prompt session
        double records the call.
        """
        if self._input_session is None:
            return
        fields: dict[str, Any] = {
            "agent": self.agent,
            "model": self.model,
            "session_id": self.session_id,
        }
        if self.reasoning_effort is not None:
            fields["reasoning"] = self.reasoning_effort
        if self.tool_approval_mode is not None:
            fields["approval"] = self.tool_approval_mode
        self._input_session.set_status(**fields)

    def _refresh_chrome(self) -> None:
        """Ask the state line for a fresh snapshot. Never blocks, never raises.

        A turn changes the counts this line reports, so it is refreshed as
        soon as the turn ends. The input session is optional and a test double
        may predate the method, hence the guarded lookup: this is bookkeeping,
        not part of the turn's contract.
        """
        refresh = getattr(self._input_session, "refresh_chrome", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:  # noqa: BLE001 — a status line must not end a turn
                pass

    def _stop_chrome(self) -> None:
        """Stop the background fetch on exit. Safe when it never started."""
        stop = getattr(self._input_session, "stop_chrome", None)
        if callable(stop):
            try:
                stop()
            except Exception:  # noqa: BLE001 — shutdown must not fail on it
                pass

    def _prompt(self) -> str:
        return self.PROMPT if self.interactive else ""

    def _continuation_prompt(self) -> str:
        return self.CONTINUATION_PROMPT if self.interactive else ""

    def _print_banner(self) -> None:
        """Show the entry header, or nothing at all.

        The banner is a terminal affordance. ``--json`` output is one JSON
        object per line and a pipe is often parsed by something; neither may
        receive a header, so both are skipped before the renderer is asked.
        """
        if self.banner is None or self.json_mode:
            return
        info = self.banner
        if not info.affordance:
            # The hint names the help command, so it is generated from the
            # command table rather than kept as a second copy of the string.
            info = replace(info, affordance=banner_affordance())
        self.renderer.banner(info)

    def _echo_command(self, line: str) -> None:
        """Mark slash input with the command prompt in an interactive run."""
        if not self.interactive:
            return
        self.renderer.command_echo(line, prefix=self.COMMAND_PROMPT)

    def _read_line(self, prompt: str) -> str:
        if self._input_session is not None:
            # prompt_toolkit paints the prompt itself; writing it here first
            # would leave a stray copy above the editable line.
            return self._input_session.read(
                self._prompt_state_cls(
                    prompt=prompt,
                    continuation=prompt == self.CONTINUATION_PROMPT,
                )
            )
        if prompt and self.interactive and self.renderer.interactive:
            # Prompts belong to a terminal on both ends. If stdout is a pipe,
            # the prompt would corrupt the redirected plain-text output.
            self._write_out(prompt)
        return self._input_fn()

    def _read_message(self, first: str) -> str:
        """Collect a message, honouring ``\\`` and ``\"\"\"`` continuations."""
        lines = [first]
        while lines[-1].rstrip().endswith("\\"):
            lines[-1] = lines[-1].rstrip()[:-1].rstrip()
            try:
                lines.append(self._read_line(self._continuation_prompt()))
            except (EOFError, KeyboardInterrupt):
                break
        text = "\n".join(lines)
        while text.count('"""') % 2 == 1:
            try:
                text += "\n" + self._read_line(self._continuation_prompt())
            except (EOFError, KeyboardInterrupt):
                break
        return text.strip()

    # -- diagnostics and history ------------------------------------------

    def _report_error(self, message: str) -> None:
        if self.json_mode:
            write_json_event(self.out, {"type": "client_error", "error": message}, None)
            return
        print(f"lucent-cli: {message}", file=self.err)

    def _write_out(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()

    def _notice(self, text: str) -> None:
        """A local status line, JSON-encoded when the stream is machine-facing."""
        if self.json_mode:
            write_json_event(self.out, {"type": "client_notice", "message": text}, None)
            return
        self._write_out(text.rstrip("\n") + "\n")

    def _setup_readline(self) -> None:
        if not self.enable_history or self.history_path is None:
            return
        try:
            import readline
        except ImportError:
            return
        self._readline = readline
        try:
            readline.read_history_file(str(self.history_path))
        except (FileNotFoundError, OSError):
            pass
        readline.set_history_length(1000)

    def _save_history(self) -> None:
        if self._input_session is not None:
            # prompt_toolkit appended each accepted line already; only the
            # readline file needs writing back.
            self._input_session.save_history()
            return
        if self._readline is None or self.history_path is None:
            return
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._readline.write_history_file(str(self.history_path))
        except (OSError, AttributeError):
            pass


def _session_id_from(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise CliError("The server did not return a session id")
    session_id = payload.get("id") or payload.get("session_id")
    if not session_id:
        raise CliError("The server did not return a session id")
    return str(session_id)


# Re-exported for the command module's session bootstrap.
__all__ = [
    "CHROME_REFRESH_SECONDS",
    "COMMAND_TABLE",
    "DEFAULT_MAX_RESUMES",
    "HELP_COMMAND",
    "HELP_COMMANDS",
    "PICKER_COMMANDS",
    "Repl",
    "SlashCommand",
    "StreamInterruptedError",
    "TurnInProgressError",
    "TurnStream",
    "_collect_chrome_counts",
    "_session_id_from",
    "banner_affordance",
    "help_text",
]
