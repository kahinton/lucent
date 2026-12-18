"""``lucent-cli chat`` — the conversational command.

The command owns three things: resolving which server-side session to talk to,
transporting one turn over the documented SSE surface, and picking between the
interactive, one-shot, and JSON modes. Rendering and the prompt loop live in
:mod:`lucent.cli.render` and :mod:`lucent.cli.repl`.

Wire contract (from the technical memories and ``api/routers/chat.py``):

* ``POST /api/chat/stream-v2`` starts a turn and streams it. The first frame is
  a ``session`` event with ``turn_id`` and **no** ``id:``.
* Terminal frames are ``turn_finished`` (status, partial) then ``done``; neither
  carries an ``id:``.
* A dropped viewer is re-attached with ``GET
  /api/chat/sessions/{id}/stream`` and the ``Last-Event-ID`` header. The header
  wins over ``after_seq``. ``usage`` rows are persisted but skipped by the
  viewer, so a gap in ``id:`` values is normal.
* A 409 means one turn at a time per session. The ``X-Lucent-Error-Code`` header
  is not reliably delivered for non-redirect errors, so the status code and the
  body detail are what this module keys off.

Sessions are real server rows: ``POST /api/chat/sessions`` creates one,
``GET /api/chat/sessions`` lists them, and ``GET
/api/chat/sessions/{id}/turn`` validates an attachment. The only local state is
a small pointer file remembering which session this host was last using. A
session is never adopted implicitly: without a pointer this host starts a new
one, and the newest server session is reachable only through ``--last``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from lucent import __version__
from lucent.cli.client import (
    ApiAuthError,
    ApiConnectionError,
    ApiError,
    ApiScopeError,
    _body_summary,
    _decode_json,
    _detail_suffix,
    _error_code,
)
from lucent.cli.config import CliConfig, config_home, save_profile_default
from lucent.cli.errors import CliError
from lucent.cli.render import BannerInfo, Renderer, short_session_id
from lucent.cli.repl import (
    Repl,
    StreamInterruptedError,
    TurnInProgressError,
    _session_id_from,
)

COMMAND_NAME = "chat"
SESSION_FILE_NAME = "chat_session.json"
HISTORY_FILE_NAME = "chat_history"

#: A turn can legitimately sit silent while a tool runs, so the stream has no
#: read timeout. Ordinary JSON calls keep a bounded one.
STREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)
REQUEST_TIMEOUT = 30.0

#: The modes ``POST /api/chat/stream-v2`` accepts (its pydantic pattern) and
#: the server's ``lucent.llm.tool_approval.APPROVAL_MODES`` tuple. There is no
#: endpoint that advertises them, so :func:`server_approval_modes` reads that
#: same constant at runtime and this tuple is only the fallback. A test pins
#: the two together so they cannot drift silently.
SERVER_APPROVAL_MODES: tuple[str, ...] = ("auto", "ask", "autopilot")

#: The baseline when neither a flag nor a profile default names a mode. ``ask``
#: is deliberate: the server default (``auto``) would run tools unprompted,
#: which a terminal-first client must not adopt by accident.
DEFAULT_APPROVAL_MODE = "ask"


# ---------------------------------------------------------------------------
# SSE parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SseFrame:
    """One dispatched SSE frame: its ``data`` plus optional id/event fields."""

    data: str
    event_id: int | None = None
    event: str | None = None


class SseParser:
    """Incremental SSE parser.

    ``feed`` accepts arbitrary chunks, including chunks that split a line or a
    frame in half; it yields only frames that are complete. Nothing is buffered
    beyond the current incomplete line, so a long stream is consumed as it
    arrives.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._data: list[str] = []
        self._event_id: int | None = None
        self._event: str | None = None

    def feed(self, chunk: str) -> list[SseFrame]:
        if not chunk:
            return []
        self._buffer += chunk
        frames: list[SseFrame] = []
        while True:
            newline = self._buffer.find("\n")
            if newline < 0:
                break
            line = self._buffer[:newline]
            self._buffer = self._buffer[newline + 1 :]
            if line.endswith("\r"):
                line = line[:-1]
            frame = self._consume(line)
            if frame is not None:
                frames.append(frame)
        return frames

    def flush(self) -> list[SseFrame]:
        """Finish a trailing line/frame that did not end in a newline."""
        frames: list[SseFrame] = []
        if self._buffer:
            line = self._buffer
            self._buffer = ""
            if line.endswith("\r"):
                line = line[:-1]
            frame = self._consume(line)
            if frame is not None:
                frames.append(frame)
        frame = self._dispatch()
        if frame is not None:
            frames.append(frame)
        return frames

    def _consume(self, line: str) -> SseFrame | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        field, separator, value = line.partition(":")
        if not separator:
            value = ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "id":
            try:
                self._event_id = int(value.strip())
            except ValueError:
                self._event_id = None
        elif field == "event":
            self._event = value
        return None

    def _dispatch(self) -> SseFrame | None:
        if not self._data and self._event_id is None and self._event is None:
            return None
        data = "\n".join(self._data)
        frame = SseFrame(data=data, event_id=self._event_id, event=self._event)
        self._data = []
        self._event_id = None
        self._event = None
        return frame


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


class ChatApi:
    """Synchronous HTTP/SSE client for the chat surface of one Lucent instance."""

    def __init__(
        self,
        config: CliConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"lucent-cli/{__version__}",
        }
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        self.config = config
        self._http = httpx.Client(
            base_url=config.host.rstrip("/"),
            headers=headers,
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ChatApi:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- session endpoints -------------------------------------------------

    def list_sessions(self, *, kind: str = "chat", limit: int = 10) -> Any:
        return self._request(
            "GET", "/api/chat/sessions", params={"kind": kind, "limit": limit}
        )

    def list_agents(self, *, status: str = "active", limit: int = 50) -> Any:
        """Agent definitions a ``cli`` key may read (read-only on the server)."""
        return self._request(
            "GET",
            "/api/definitions/agents",
            params={"status": status, "limit": limit},
        )

    def list_models(self) -> Any:
        """The models this server offers the signed-in user for chat turns.

        ``GET /api/chat/models`` accepts the bearer credential and is inside
        the CLI allowlist's ``/api/chat`` surface; it is the same list the web
        picker uses. It is not a validation endpoint — the CLI does not
        validate ``/model`` against the server today.
        """
        return self._request("GET", "/api/chat/models")

    def create_session(
        self, *, model: str | None = None, agent_id: str | None = None
    ) -> Any:
        body: dict[str, Any] = {}
        if model:
            body["model"] = model
        if agent_id:
            body["agent_id"] = agent_id
        return self._request("POST", "/api/chat/sessions", json=body)

    def get_turn(self, session_id: str) -> dict[str, Any] | None:
        payload = self._request(
            "GET", f"/api/chat/sessions/{quote(session_id, safe='')}/turn"
        )
        if isinstance(payload, Mapping):
            turn = payload.get("turn")
            return dict(turn) if isinstance(turn, Mapping) else None
        return None

    def cancel_turn(self, turn_id: str) -> Any:
        return self._request(
            "POST", f"/api/chat/turns/{quote(turn_id, safe='')}/cancel"
        )

    def identity(self) -> dict[str, Any] | None:
        """Who the stored credential belongs to, when the server says.

        The banner needs an identity, not a permission check. A ``cli``-scoped
        key is denied ``/api/users/me`` on current server builds, so a scope
        error means "not exposed here", not "broken"; a rejected key is a real
        authentication error and is left for the caller to report.
        """
        try:
            payload = self._request("GET", "/api/users/me")
        except ApiScopeError:
            return None
        except ApiError as exc:
            if isinstance(exc, ApiAuthError):
                raise
            return None
        return dict(payload) if isinstance(payload, Mapping) else None

    def resolve_interaction(
        self,
        request_id: str,
        *,
        session_id: str | None = None,
        decision: str | None = None,
        remember: bool = False,
        note: str = "",
        answer: str = "",
        choice: str | None = None,
        answers: list[dict[str, Any]] | None = None,
    ) -> Any:
        body: dict[str, Any] = {"session_id": session_id}
        if decision is not None:
            body.update(
                {"decision": decision, "remember": bool(remember), "note": note}
            )
        else:
            body.update({"answer": answer, "choice": choice})
            if answers is not None:
                body["answers"] = answers
        # REST route, bearer-authenticated: the CLI can answer both tool
        # approvals and clarifying questions. (The browser route this used to
        # call accepted only a session cookie, so a CLI key was redirected and
        # the answer was lost.)
        return self._request(
            "POST",
            f"/api/chat/interactions/{quote(request_id, safe='')}/resolve",
            json=body,
        )

    # -- turns -------------------------------------------------------------

    def submit_turn(
        self,
        *,
        session_id: str,
        text: str,
        model: str | None = None,
        agent_id: str | None = None,
        tool_approval_mode: str | None = None,
        reasoning_effort: str | None = None,
    ) -> Iterator[tuple[dict[str, Any], int | None]]:
        body: dict[str, Any] = {
            "messages": [{"role": "user", "content": text}],
            "session_id": session_id,
        }
        if model:
            body["model"] = model
        if agent_id:
            body["agent_id"] = agent_id
        if tool_approval_mode:
            body["tool_approval_mode"] = tool_approval_mode
        if reasoning_effort:
            # A per-turn override; unset lets the session's saved effort apply.
            body["reasoning_effort"] = reasoning_effort
        with self._stream("POST", "/api/chat/stream-v2", json=body) as response:
            yield from self._iter_frames(response)

    def resume_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        last_event_id: int | None = None,
    ) -> Iterator[tuple[dict[str, Any], int | None]]:
        headers: dict[str, str] = {}
        if last_event_id is not None:
            # The exact id actually received. The server prefers this over
            # after_seq and replays strictly after it; the cursor can have
            # holes where ``usage`` rows were filtered, so never add one.
            headers["Last-Event-ID"] = str(int(last_event_id))
        params = {"turn_id": turn_id}
        path = f"/api/chat/sessions/{quote(session_id, safe='')}/stream"
        with self._stream("GET", path, params=params, headers=headers) as response:
            yield from self._iter_frames(response)

    # -- request plumbing --------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        try:
            response = self._http.request(
                method, path, params=params, json=json, timeout=REQUEST_TIMEOUT
            )
        except httpx.HTTPError as exc:
            raise ApiConnectionError(self._unreachable(exc)) from exc
        self._raise_for_response(response)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            summary = _body_summary(response)
            suffix = f": {summary}" if summary else ""
            raise ApiError(
                f"The server returned a non-JSON response "
                f"(HTTP {response.status_code}){suffix}.",
                status_code=response.status_code,
            ) from None

    @contextlib.contextmanager
    def _stream(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[httpx.Response]:
        request_headers = {"Accept": "text/event-stream"}
        if headers:
            request_headers.update(headers)
        try:
            with self._http.stream(
                method,
                path,
                params=params,
                json=json,
                headers=request_headers,
                timeout=STREAM_TIMEOUT,
            ) as response:
                if response.status_code >= 400:
                    # The body must be read before it can be decoded as JSON.
                    response.read()
                    self._raise_for_response(response)
                yield response
        except httpx.HTTPError as exc:
            raise StreamInterruptedError(self._interrupted(exc)) from exc

    def _iter_frames(
        self, response: httpx.Response
    ) -> Iterator[tuple[dict[str, Any], int | None]]:
        parser = SseParser()
        try:
            for chunk in response.iter_text():
                for frame in parser.feed(chunk):
                    payload = _decode_frame(frame)
                    if payload is not None:
                        yield payload, frame.event_id
            for frame in parser.flush():
                payload = _decode_frame(frame)
                if payload is not None:
                    yield payload, frame.event_id
        except httpx.HTTPError as exc:
            raise StreamInterruptedError(self._interrupted(exc)) from exc

    def _raise_for_response(self, response: httpx.Response) -> None:
        status = response.status_code
        if status in (301, 302, 303, 307, 308):
            raise ApiAuthError(
                "This server endpoint requires a browser session, so the CLI "
                "credential cannot complete it.",
                status_code=status,
            )
        if status < 400:
            return

        payload = _decode_json(response)
        detail = _detail_suffix(response, payload)
        code = _error_code(payload)
        lowered = (detail or "").lower()
        if status == 409 and ("turn" in lowered or code == "turn_in_progress"):
            raise TurnInProgressError(
                "A turn is already running for this session. Wait for it to "
                "finish, or cancel it, then try again.",
                status_code=status,
                error_code=code,
                payload=payload,
            )
        if status == 401:
            raise ApiAuthError(
                f"Authentication failed (HTTP 401){detail}. "
                "Run `lucent-cli auth login` to sign in.",
                status_code=status,
                error_code=code,
                payload=payload,
            )
        if status == 403:
            raise ApiScopeError(
                f"Permission denied (HTTP 403){detail}.",
                status_code=status,
                error_code=code,
                payload=payload,
            )
        if status == 404:
            message = f"Not found (HTTP 404){detail}."
        elif status == 429:
            message = f"Rate limited (HTTP 429){detail}. Wait a moment and try again."
        elif status >= 500:
            message = f"Server error (HTTP {status}){detail}."
        else:
            message = f"Request failed (HTTP {status}){detail}."
        raise ApiError(
            message,
            status_code=status,
            error_code=code,
            payload=payload,
        )

    def _unreachable(self, exc: Exception) -> str:
        reason = str(exc).strip() or exc.__class__.__name__
        return (
            f"Cannot reach Lucent at {self.config.host}: {reason}. "
            "Check that the server is running and that --host is correct."
        )

    def _interrupted(self, exc: Exception) -> str:
        reason = str(exc).strip() or exc.__class__.__name__
        return (
            f"The connection to {self.config.host} was interrupted: {reason}."
        )


def _decode_frame(frame: SseFrame) -> dict[str, Any] | None:
    if not frame.data:
        return None
    try:
        payload = json.loads(frame.data)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Session continuity
# ---------------------------------------------------------------------------


class SessionResolution(str):
    """The chosen session id, carrying how it was chosen.

    It *is* the id: every caller that compares the result to a string keeps
    working. The entry banner additionally needs to know whether this terminal
    started the conversation or attached to one, and — when the server reports
    it — the title, so that provenance rides along as attributes.
    """

    created: bool
    title: str | None

    def __new__(
        cls, session_id: str, *, created: bool = False, title: str | None = None
    ) -> SessionResolution:
        instance = super().__new__(cls, str(session_id))
        instance.created = bool(created)
        instance.title = title
        return instance

    def __repr__(self) -> str:
        return (
            f"SessionResolution({str(self)!r}, created={self.created!r}, "
            f"title={self.title!r})"
        )


class SessionStore:
    """A tiny pointer to the session this host was last using.

    This is not a session store: the conversation lives on the server. The
    file only remembers *which* ``llm_sessions`` row to attach to next time.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else config_home() / SESSION_FILE_NAME

    def load(self, host: str | None = None) -> str | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        stored_host = data.get("host")
        if host and stored_host and stored_host != host:
            return None
        session_id = data.get("session_id")
        return str(session_id) if session_id else None

    def save(self, session_id: str, host: str | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {"session_id": str(session_id), "host": host}
        temporary = self.path.with_name(self.path.name + ".tmp")
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            os.replace(temporary, self.path)
        except OSError:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise

    def clear(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()


def resolve_session(
    api: ChatApi,
    store: SessionStore,
    *,
    config: CliConfig,
    requested_session: str | None = None,
    new: bool = False,
    last: bool = False,
    model: str | None = None,
    agent: str | None = None,
) -> SessionResolution:
    """Decide which server session this invocation talks to.

    The order is deliberate and has no implicit adoption step:

    1. ``--session <id>`` — explicit, and missing ids are an error.
    2. ``--new`` — always a fresh session.
    3. ``--last`` — explicitly resume the newest server session.
    4. the CLI's own pointer file — the session *this host* last used.
    5. create a new session.

    Rung 5 is the default for a machine with no pointer. It used to be "adopt
    whatever server session is newest", which silently dropped a user into a
    conversation the web UI had created; that is gone. A recent session is
    still reachable, but only by asking for it with ``--last``.

    The result compares equal to the session id; ``created`` and ``title``
    exist so the entry banner can say NEW versus RESUMED.
    """
    if requested_session:
        try:
            api.get_turn(requested_session)
        except ApiError as exc:
            if exc.status_code == 404:
                raise CliError(f"Session {requested_session} was not found.") from exc
            raise
        store.save(requested_session, config.host)
        return SessionResolution(requested_session)

    if not new and not last:
        saved = store.load(config.host)
        if saved:
            try:
                api.get_turn(saved)
                return SessionResolution(saved)
            except ApiError as exc:
                if exc.status_code != 404:
                    raise
                store.clear()

    if last:
        try:
            listed = api.list_sessions(kind="chat", limit=1)
        except ApiError:
            listed = None
        for item in _session_items(listed):
            session_id = item.get("id")
            if session_id:
                store.save(str(session_id), config.host)
                return SessionResolution(str(session_id), title=_title_of(item))

    created = api.create_session(model=model, agent_id=agent)
    session_id = _session_id_from(created)
    store.save(session_id, config.host)
    return SessionResolution(session_id, created=True, title=_title_of(created))


def _title_of(payload: Any) -> str | None:
    """A session's title, when the payload carries one."""
    if not isinstance(payload, Mapping):
        return None
    title = payload.get("title")
    if not isinstance(title, str):
        return None
    return " ".join(title.split()) or None


def _session_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        items = payload.get("items")
    elif isinstance(payload, list):
        items = payload
    else:
        items = None
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, Mapping)]


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


def add_parser(subparsers: Any) -> Any:
    """Attach the ``chat`` command to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Chat with Lucent in the terminal",
        description=(
            "Chat with Lucent in the terminal. With no message, opens an "
            "interactive session; with a message, sends one turn and exits."
        ),
    )
    parser.add_argument(
        "message",
        nargs="*",
        help="One-shot message; omit for an interactive session",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--new",
        action="store_true",
        help="Start a fresh session instead of resuming the last one",
    )
    target.add_argument(
        "--session",
        metavar="ID",
        help="Attach to an existing session id",
    )
    target.add_argument(
        "--last",
        action="store_true",
        help=(
            "Resume the most recent server session. Explicit opt-in only: a "
            "bare invocation never adopts a session this host did not start."
        ),
    )
    parser.add_argument(
        "--model",
        metavar="MODEL",
        help="Model for this invocation (overrides the profile default)",
    )
    parser.add_argument(
        "--agent",
        metavar="AGENT",
        help="Agent definition for this invocation (overrides the profile default)",
    )
    parser.add_argument(
        "--reasoning",
        metavar="LEVEL",
        default=None,
        help=(
            "Reasoning effort for this invocation, from the levels the model "
            "allows (overrides the profile default)"
        ),
    )
    parser.add_argument(
        "--approval",
        choices=SERVER_APPROVAL_MODES,
        default=None,
        help=(
            "Tool approval mode for this invocation (alias: --tool-approval). "
            "Only 'ask' is accepted without a terminal."
        ),
    )
    parser.add_argument(
        "--tool-approval",
        choices=SERVER_APPROVAL_MODES,
        default=None,
        help="Tool permission mode for this invocation (alias for --approval)",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colour even on a terminal",
    )
    return parser


def run(args: Any, config: CliConfig) -> int:
    """Dispatch ``lucent-cli chat`` (registered as ``COMMANDS['chat']``)."""
    text = _message_text(args)
    model = getattr(args, "model", None) or config.default_model
    agent = getattr(args, "agent", None) or config.default_agent
    requested_session = getattr(args, "session", None)
    start_new = bool(getattr(args, "new", False))
    resume_last = bool(getattr(args, "last", False))
    # Precedence for this invocation: explicit flag, then the profile default;
    # a slash command inside the session can still override it for the turn.
    reasoning_effort, tool_approval_mode = resolve_turn_settings(args, config)
    # Client-executed tools get one directory, never a default: an explicit
    # flag wins, then the profile grant, then no grant at all (unavailable).
    local_root = (
        getattr(args, "local_root", None)
        or config.local_root
        or None
    )
    # An unattended run must stay answerable: anything but `ask` would let
    # tools run with nobody there to approve them.
    _require_attended_approval(tool_approval_mode, config)
    no_color = bool(getattr(args, "no_color", False))

    store = SessionStore()
    try:
        with ChatApi(config) as api:
            resolution = resolve_session(
                api,
                store,
                config=config,
                requested_session=requested_session,
                new=start_new,
                last=resume_last,
                model=model,
                agent=agent,
            )
            renderer = Renderer(
                sys.stdout,
                color=False if no_color else None,
            )
            banner = _banner_for(
                api=api,
                config=config,
                resolution=resolution,
                agent=agent,
                model=model,
                interactive=renderer.interactive,
            )
            repl = Repl(
                api=api,
                session_id=str(resolution),
                renderer=renderer,
                json_mode=config.json_output,
                model=model,
                agent=agent,
                tool_approval_mode=tool_approval_mode,
                reasoning_effort=reasoning_effort,
                local_root=local_root,
                approval_modes=server_approval_modes(),
                reasoning_loader=_reasoning_loader(api),
                settings_writer=_settings_writer(config),
                store=store,
                history_path=config_home() / HISTORY_FILE_NAME,
                enable_history=_stdin_is_tty(),
                banner=banner,
                completion_sources=_completion_sources(
                    api,
                    interactive=renderer.interactive and not config.json_output,
                ),
                candidate_loader=_candidate_loader(api, config),
            )
            if text:
                return repl.run_once(text)
            return repl.run()
    except KeyboardInterrupt:
        return 130


# ---------------------------------------------------------------------------
# Turn settings (reasoning effort and tool approval)
# ---------------------------------------------------------------------------


def _clean_setting(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def server_approval_modes() -> tuple[str, ...]:
    """The approval modes the server's turn endpoint accepts.

    No endpoint advertises them: the request model validates the value against
    its own pattern, and the engine's policy lives in
    ``lucent.llm.tool_approval.APPROVAL_MODES``. Reading that constant keeps
    the picker equal to the validator instead of a second copy that drifts.
    """
    try:
        from lucent.llm.tool_approval import APPROVAL_MODES
    except Exception:  # noqa: BLE001 — a host without the server package
        return SERVER_APPROVAL_MODES
    modes = tuple(str(mode) for mode in APPROVAL_MODES)
    return modes or SERVER_APPROVAL_MODES


def resolve_turn_settings(
    args: Any, config: CliConfig
) -> tuple[str | None, str]:
    """Resolve ``(reasoning_effort, approval_mode)`` for this invocation.

    Precedence is explicit flag, then the persisted profile default; a slash
    command later overrides the result for the session only. The approval
    fallback is the CLI's ``ask`` baseline, never the server's ``auto``.
    """
    reasoning = _clean_setting(getattr(args, "reasoning", None)) or _clean_setting(
        config.default_reasoning_effort
    )
    approval = (
        _clean_setting(getattr(args, "approval", None))
        or _clean_setting(getattr(args, "tool_approval", None))
        or _clean_setting(config.default_approval_mode)
        or DEFAULT_APPROVAL_MODE
    ).lower()
    modes = server_approval_modes()
    if approval not in modes:
        raise CliError(
            f"Unknown approval mode {approval!r} "
            f"(expected one of: {', '.join(modes)})."
        )
    return reasoning, approval


def _require_attended_approval(mode: str, config: CliConfig) -> None:
    """Refuse an unattended run that would let tools run without approval."""
    if mode == DEFAULT_APPROVAL_MODE:
        return
    if _stdin_is_tty() and not config.json_output:
        return
    raise CliError(
        f"Refusing to run with approval mode {mode!r} without a terminal: "
        "tools would run unattended. Use --approval ask for a piped or "
        "--json run.",
        code="unattended_approval",
    )


def _reasoning_levels(api: ChatApi, model: str | None) -> list[str]:
    """The reasoning levels the server reports for *model* (empty if none)."""
    payload = api.list_models()
    raw = payload.get("models") if isinstance(payload, Mapping) else payload
    default = payload.get("default") if isinstance(payload, Mapping) else None
    chosen: Mapping[str, Any] | None = None
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get("id") or "")
            if model and item_id == model:
                chosen = item
                break
            if not model and default and item_id == str(default):
                chosen = item
                break
    if chosen is None:
        return []
    return [str(level) for level in (chosen.get("reasoning_efforts") or [])]


def _reasoning_loader(
    api: ChatApi,
) -> Callable[[str | None], list[str]]:
    """Bind the model list to the REPL's reasoning-picker contract."""

    def load(model: str | None) -> list[str]:
        return _reasoning_levels(api, model)

    return load


def _settings_writer(config: CliConfig) -> Callable[[str, str], None]:
    """Bind a slash-command choice to the profile default it persists."""

    def write(kind: str, value: str) -> None:
        key = {
            "reasoning": "default_reasoning_effort",
            "approval": "default_approval_mode",
        }.get(kind)
        if key is None:
            raise CliError(f"Unknown setting {kind!r}.")
        save_profile_default(
            key,
            value,
            profile=config.profile,
            path=config.config_path,
        )

    return write


def _completion_sources(
    api: ChatApi, *, interactive: bool
) -> dict[str, tuple[str, ...]]:
    """What tab completion may offer before any picker has been opened.

    Sessions are cheap to list and were already fetched here, so they stay.
    Agent and model names are loaded lazily by their pickers instead: each
    costs a request, and a terminal may never ask for either. Failing to list
    sessions is not worth failing a chat over — the menu just has no session
    ids in it until the session picker loads them.
    """
    if not interactive:
        return {}
    try:
        listed = api.list_sessions(kind="chat", limit=50)
    except (ApiError, CliError):
        return {}
    ids = [str(item["id"]) for item in _session_items(listed) if item.get("id")]
    return {"sessions": tuple(ids)}


def _candidate_loader(
    api: ChatApi, config: CliConfig
) -> Callable[[str], list[tuple[str, str]]]:
    """Bind the wire to the REPL's picker contract.

    The REPL asks for a kind and gets ``(value, label)`` pairs; only this
    module knows which endpoint answers each kind. Exceptions are left to
    propagate — the REPL turns them into the one-line "could not list ..."
    notice.
    """

    def load(kind: str) -> list[tuple[str, str]]:
        return _pick_candidates(api, kind, config=config)

    return load


def _pick_candidates(
    api: ChatApi, kind: str, *, config: CliConfig
) -> list[tuple[str, str]]:
    """The picker rows for *kind*, from the endpoints a ``cli`` key may read."""
    if kind == "agents":
        return _agent_pairs(api.list_agents(status="active"))
    if kind == "models":
        try:
            return _model_pairs(api.list_models())
        except ApiError:
            # The CLI has no model-validation endpoint of its own. If the chat
            # model listing is refused or unreachable, the one model id this
            # host already knows is the profile default — never an invented id.
            default = str(config.default_model or "").strip()
            if default:
                return [(default, default)]
            raise
    if kind == "sessions":
        return _session_pairs(api.list_sessions(kind="chat", limit=20))
    raise CliError(f"Unknown picker source {kind!r}.")


def _agent_pairs(payload: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in _session_items(payload):
        name = item.get("name") or item.get("id")
        if not name:
            continue
        name = str(name)
        if name in seen:
            continue
        seen.add(name)
        pairs.append((name, name))
    return pairs


def _model_pairs(payload: Any) -> list[tuple[str, str]]:
    raw = payload.get("models") if isinstance(payload, Mapping) else payload
    if not isinstance(raw, list):
        return []
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, Mapping):
            model_id = item.get("id")
            name = item.get("name")
        else:
            model_id, name = item, None
        if not model_id:
            continue
        model_id = str(model_id)
        if model_id in seen:
            continue
        seen.add(model_id)
        label = f"{model_id}  {name}" if name and str(name) != model_id else model_id
        pairs.append((model_id, label))
    return pairs


def _session_pairs(payload: Any) -> list[tuple[str, str]]:
    """Recent sessions, newest first (the server orders them that way)."""
    pairs: list[tuple[str, str]] = []
    for item in _session_items(payload):
        session_id = item.get("id")
        if not session_id:
            continue
        session_id = str(session_id)
        title = _title_of(item)
        label = short_session_id(session_id)
        if title:
            label = f"{label}  {title}"
        pairs.append((session_id, label))
    return pairs


def _banner_for(
    *,
    api: ChatApi,
    config: CliConfig,
    resolution: str,
    agent: str | None,
    model: str | None,
    interactive: bool,
) -> BannerInfo | None:
    """Build the entry header, or ``None`` when nothing may be printed.

    ``resolution`` is the id string; when it is a
    :class:`SessionResolution` its ``created``/``title`` provenance is used.
    Piped stdout and ``--json`` must stay byte-clean, so this is skipped
    entirely there — including the identity and title lookups, which are only
    worth a request when a person will read the result.
    """
    if not interactive or config.json_output:
        return None
    session_id = str(resolution)
    created = bool(getattr(resolution, "created", False))
    title = getattr(resolution, "title", None)
    if title is None and not created:
        # Display-only: read the chosen session's title so the header names
        # the conversation. It never selects a session or changes the pointer.
        title = _session_title(api, session_id)
    return BannerInfo(
        version=__version__,
        host=config.host,
        identity=_identity_text(api, config),
        agent=agent,
        model=model,
        session_id=session_id,
        session_created=created,
        session_title=title,
    )


def _identity_text(api: ChatApi, config: CliConfig) -> str | None:
    """Who the stored key belongs to, or ``None`` when nobody is signed in."""
    if not config.api_key:
        return None
    try:
        payload = api.identity()
    except ApiAuthError:
        # A rejected key is not a signed-in session; say so instead of
        # implying an identity the server refused.
        return None
    label = _identity_label(payload)
    if label:
        return f"signed in as {label}"
    return "signed in (cli key; identity is not exposed by this server)"


def _identity_label(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    display = payload.get("display_name")
    email = payload.get("email")
    identifier = payload.get("id")
    if display and email:
        return f"{display} <{email}>"
    if email:
        return str(email)
    if display:
        return str(display)
    if identifier:
        return str(identifier)
    return None


def _session_title(api: ChatApi, session_id: str) -> str | None:
    """The server-side title of *session_id*, if the server reports one."""
    try:
        # A bounded page, not a search: the session in use is recent by
        # construction (this host just attached to it). Not found means no
        # title shown, never a different session chosen.
        listed = api.list_sessions(kind="chat", limit=25)
    except ApiError:
        return None
    for item in _session_items(listed):
        if str(item.get("id") or "") == session_id:
            return _title_of(item)
    return None


def _message_text(args: Any) -> str:
    message = getattr(args, "message", None)
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, (list, tuple)):
        return " ".join(str(part) for part in message).strip()
    return ""


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


COMMANDS = {COMMAND_NAME: run}

__all__ = [
    "ChatApi",
    "COMMANDS",
    "SessionResolution",
    "SessionStore",
    "SseFrame",
    "SseParser",
    "add_parser",
    "resolve_session",
    "run",
]
