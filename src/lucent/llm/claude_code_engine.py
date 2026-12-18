"""Claude Code engine — the official Claude Agent SDK (``claude-agent-sdk``).

Drives the Claude Code CLI (bundled with the SDK) via the SDK's ``query()`` /
``ClaudeSDKClient`` API, mapping SDK messages to Lucent's normalized
``SessionEvent`` stream. Supports Anthropic-native models and models from a local
provider (Ollama >= 0.14 serves the Anthropic Messages API) via ``ANTHROPIC_BASE_URL``
— see ``lucent.llm.engine_injection``.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import tempfile
from typing import Any, Callable

from lucent.llm.engine import (
    LLMEngine,
    SessionEvent,
    SessionEventType,
)
from lucent.llm.engine_injection import backend_local_injection
from lucent.llm.mcp_translate import to_claude_allowed_tools, to_claude_mcp_servers
from lucent.llm.token_usage import normalize_token_usage
from lucent.logging import get_logger

logger = get_logger("llm.claude_code")

# The SDK forwards a string system prompt as `--system-prompt <text>`, i.e. one
# argv element. Linux caps a single argv element at MAX_ARG_STRLEN (128 KiB), so
# a large system message — a request-review prompt embeds every task output —
# fails at process start with `[Errno 7] Argument list too long` before the model
# ever sees it. Above this budget the same text is handed to the CLI as a file
# (`--system-prompt-file`), which costs one short path in argv. Nothing is
# truncated: the file carries the prompt verbatim.
SYSTEM_PROMPT_ARGV_MAX_BYTES = 96 * 1024

#: Linux caps one argv element at MAX_ARG_STRLEN (32 * PAGE_SIZE = 128 KiB).
#: Measured on this stack: 131071 bytes is the largest single argument execve
#: accepts; one byte more fails with E2BIG. Kept as a named constant so a
#: launch failure can state the bound instead of echoing a bare Errno 7.
ARGV_PER_ELEMENT_LIMIT_BYTES = 128 * 1024

_ClaudeAgentOptions: Any = None
_query: Any = None
_sdk_available: bool | None = None


class ClaudeCodeLaunchError(RuntimeError):
    """The Claude Code CLI could not be started for this session.

    Carries an argv overflow (E2BIG) so a review task that never launched
    leaves an actionable reason — payload sizes and the fix — instead of the
    SDK's opaque ``[Errno 7] Argument list too long``.
    """


def _is_argv_overflow(exc: BaseException) -> bool:
    """True when ``exc`` is an execve argv-length failure (E2BIG).

    The SDK wraps the underlying ``OSError`` in a ``CLIConnectionError`` whose
    text is ``Failed to start Claude Code: [Errno 7] Argument list too long``,
    so the errno is not always reachable as an attribute. Walk the cause chain
    for ``OSError(E2BIG)`` and fall back to the message the SDK emits.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno == errno.E2BIG:
            return True
        if "[Errno 7]" in str(current) or "Argument list too long" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


def _argv_overflow_error(
    system_message: str, prompt: str, cause: BaseException
) -> ClaudeCodeLaunchError:
    """Build the actionable error recorded when the CLI cannot be launched."""
    return ClaudeCodeLaunchError(
        "Claude Code could not start: a process argument exceeded the OS "
        f"argument-vector limit ({ARGV_PER_ELEMENT_LIMIT_BYTES} bytes per "
        "argument, E2BIG). "
        f"system prompt: {len(system_message.encode('utf-8'))} bytes; "
        f"task prompt: {len(prompt.encode('utf-8'))} bytes. "
        "Large prompts must be delivered out of band (stdin or "
        "--system-prompt-file), not through argv. Original error: "
        f"{cause}"
    )


def _system_prompt_exceeds_argv_budget(system_message: str) -> bool:
    """True when the system prompt cannot be passed as one argv element."""
    return len(system_message.encode("utf-8")) > SYSTEM_PROMPT_ARGV_MAX_BYTES


def _write_system_prompt_file(system_message: str) -> str:
    """Write the system prompt verbatim to a temp file and return its path.

    The CLI reads the path while starting, so the file must outlive
    ``_build_options``; ``_run`` removes it once the session has ended.
    """
    fd, path = tempfile.mkstemp(prefix="lucent-system-prompt-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(system_message)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _ensure_sdk() -> bool:
    """Lazily import the Claude Agent SDK. Returns True if available."""
    global _ClaudeAgentOptions, _query, _sdk_available
    if _sdk_available is not None:
        return _sdk_available
    try:
        from claude_agent_sdk import ClaudeAgentOptions, query

        _ClaudeAgentOptions, _query = ClaudeAgentOptions, query
        _sdk_available = True
    except ImportError:
        _sdk_available = False
    return _sdk_available


def resolve_claude_cli_path(audit_context: dict[str, Any] | None = None) -> str | None:
    """Optional CLI override. The SDK bundles its own CLI, so this is opt-in.

    Precedence: backend config ``cli_path`` → ``CLAUDE_CLI_PATH`` env → None (use
    the SDK's bundled CLI).
    """
    backend = (audit_context or {}).get("engine_backend") or {}
    configured = (backend.get("config") or {}).get("cli_path")
    if configured:
        return str(configured)
    env_value = os.environ.get("CLAUDE_CLI_PATH", "").strip()
    return env_value or None


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


#: Permission modes the Claude Agent SDK accepts.
_PERMISSION_MODES = frozenset(
    {"default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"}
)


def _resolve_permission_mode(
    audit_context: dict[str, Any] | None, *, approve_permissions: bool
) -> str:
    """Pick the permission mode for this session.

    Precedence: an explicit ``permission_mode`` in the audit context (used by an
    unattended remote session, which has no human to approve anything) →
    ``CLAUDE_PERMISSION_MODE`` env → ``acceptEdits`` when permissions were
    granted, else ``default``.

    ``acceptEdits`` auto-approves file edits but still prompts for shell
    commands. A daemon or remote session has nobody to answer that prompt, so it
    must not rely on the default; callers that know they are unattended pass
    ``bypassPermissions`` explicitly.
    """
    requested = str((audit_context or {}).get("permission_mode") or "").strip()
    if requested in _PERMISSION_MODES:
        return requested
    env_value = os.environ.get("CLAUDE_PERMISSION_MODE", "").strip()
    if env_value in _PERMISSION_MODES:
        return env_value
    return "acceptEdits" if approve_permissions else "default"


#: Default cap on model turns in one session.
#:
#: Generous for real work — a long task uses tens of turns — but small enough
#: that a model which answers without ever calling a tool stops in minutes
#: rather than hours. One verification task ran ~15 turns/minute for 26 minutes
#: (several hundred turns, zero tool calls) with no cap in place.
DEFAULT_MAX_TURNS = int(os.environ.get("CLAUDE_MAX_TURNS", "120"))


def _resolve_max_turns(audit_context: dict[str, Any] | None) -> int | None:
    """Turn cap for this session: explicit override → env → default.

    ``0`` (or a negative value) disables the cap for callers that genuinely
    need an unbounded session; everything else is capped, because an uncapped
    session has no way to stop a model that keeps replying without acting.
    """
    requested = (audit_context or {}).get("max_turns")
    if requested is not None:
        try:
            value = int(requested)
        except (TypeError, ValueError):
            value = DEFAULT_MAX_TURNS
        return value if value > 0 else None
    return DEFAULT_MAX_TURNS or None


def _claude_approval_callback(approval: Any) -> Any:
    """Build the SDK's ``can_use_tool`` callback around an ``EngineApproval``.

    Claude Code reports MCP tools as ``mcp__<server>__<tool>``, which is exactly
    the shape ``EngineApproval.should_gate`` understands: Lucent's own server is
    skipped (its tools are already gated server-side), external servers and
    built-ins (``Bash``, ``Write``, …) prompt.

    A denial returns ``PermissionResultDeny`` with the note, so the model reads
    the refusal as a tool error with a reason instead of silently retrying.
    """

    async def can_use_tool(tool_name: str, tool_input: Any, _context: Any) -> Any:
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        if not approval.should_gate(tool_name):
            return PermissionResultAllow()
        decision = await approval.request(
            tool_name, tool_input if isinstance(tool_input, dict) else {}
        )
        if decision.approved:
            return PermissionResultAllow()
        return PermissionResultDeny(message=decision.as_tool_result(tool_name))

    return can_use_tool


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # ToolResultBlock content can be a list of text blocks.
        chunks = []
        for part in value:
            if isinstance(part, dict) and part.get("type") == "text":
                chunks.append(str(part.get("text", "")))
            elif isinstance(part, str):
                chunks.append(part)
        return "\n".join(c for c in chunks if c) or None
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def _result_error_detail(message: Any) -> str | None:
    """Describe why a ResultMessage reported an error.

    The SDK carries ``errors``, ``api_error_status`` and ``terminal_reason`` on
    the message; none were previously read, so every failure was recorded as
    the same content-free sentence. Returns ``None`` when the message carries
    no diagnostic fields.
    """
    bits: list[str] = []
    errors = _as_text(_attr(message, "errors"))
    if errors:
        bits.append(errors)
    for field in ("api_error_status", "terminal_reason"):
        value = _attr(message, field)
        if value not in (None, ""):
            bits.append(f"{field}={value}")
    return "; ".join(bits) or None


class ClaudeCodeEngine(LLMEngine):
    """LLM engine backed by the Claude Agent SDK (Claude Code)."""

    @property
    def name(self) -> str:
        return "claude_code"

    @staticmethod
    async def _native_env(audit_context: dict[str, Any] | None) -> dict[str, str]:
        """Anthropic API key for the native (non-local) path, from the provider store."""
        org_id = str((audit_context or {}).get("organization_id") or "").strip() or None
        try:
            from lucent.model_discovery import resolve_provider_credential

            key = await resolve_provider_credential("anthropic", org_id=org_id)
        except Exception:
            return {}
        return {"ANTHROPIC_API_KEY": key} if key else {}

    def _build_options(
        self,
        *,
        model: str,
        system_message: str,
        mcp_config: dict | None,
        reasoning_effort: str | None,
        approve_permissions: bool,
        provider_session_id: str | None,
        resume: bool,
        audit_context: dict[str, Any] | None,
        include_partial: bool,
        native_env: dict[str, str] | None = None,
        approval: Any = None,
        system_prompt_path: str | None = None,
    ) -> Any:
        if not _ensure_sdk():
            raise RuntimeError(
                "Claude Code engine requires the claude-agent-sdk package. "
                "Install with: pip install claude-agent-sdk"
            )
        backend = (audit_context or {}).get("engine_backend")
        injection = backend_local_injection("claude_code", backend, model=model)

        env: dict[str, str] = {}
        if injection is not None:
            env.update(injection.kwargs.get("env") or {})
        elif native_env:
            env.update(native_env)

        kwargs: dict[str, Any] = {
            "model": model,
            "permission_mode": _resolve_permission_mode(
                audit_context, approve_permissions=approve_permissions
            ),
            "include_partial_messages": include_partial,
        }
        # A turn cap is the only thing that bounds a reasoning loop. A session
        # whose model keeps replying without ever emitting a tool call will run
        # until the wall-clock timeout, and a wall clock is a poor bound: a
        # 1-hour timeout at ~4s/turn buys several hundred useless turns. Turns
        # measure the actual waste, so they are capped by default.
        max_turns = _resolve_max_turns(audit_context)
        if max_turns:
            kwargs["max_turns"] = max_turns
        # The SDK's can_use_tool callback is the native seam for "may this run?".
        # It is only wired when the conversation asked for approval, because a
        # callback also disables the CLI's own auto-approval shortcuts.
        if approval is not None and getattr(approval, "enabled", False):
            kwargs["can_use_tool"] = _claude_approval_callback(approval)
        if system_message:
            if system_prompt_path:
                # `--system-prompt-file <path>`: the text never touches argv.
                kwargs["system_prompt"] = {"type": "file", "path": system_prompt_path}
            else:
                kwargs["system_prompt"] = system_message
        mcp_servers = to_claude_mcp_servers(mcp_config)
        if mcp_servers:
            kwargs["mcp_servers"] = mcp_servers
            # Attaching a server does not authorise its tools. Without an
            # allowlist (or a can_use_tool callback, which daemon sessions
            # deliberately do not install) Claude Code reports every MCP call
            # as "you haven't granted it yet" and the model cannot use a single
            # tool — the exact shape that made post-completion reviews unable
            # to perform their mandatory memory updates. The carrier already
            # states the policy (`tools: ["*"]`); hand it over.
            allowed_tools = to_claude_allowed_tools(mcp_config)
            if allowed_tools:
                kwargs["allowed_tools"] = allowed_tools
        if reasoning_effort:
            kwargs["effort"] = reasoning_effort
        if env:
            kwargs["env"] = env
        cli_path = resolve_claude_cli_path(audit_context)
        if cli_path:
            kwargs["cli_path"] = cli_path
        if provider_session_id:
            if resume:
                kwargs["resume"] = provider_session_id
            else:
                kwargs["session_id"] = provider_session_id
        return _ClaudeAgentOptions(**kwargs)

    async def run_session(
        self,
        model: str,
        system_message: str,
        prompt: str,
        mcp_config: dict | None = None,
        timeout: int = 300,
        reasoning_effort: str | None = None,
        provider_session_id: str | None = None,
        resume: bool = False,
        message_history: list[dict[str, Any]] | None = None,
        hooks: list[dict[str, Any]] | None = None,
        audit_context: dict[str, Any] | None = None,
        enable_config_discovery: bool = False,
        approve_permissions: bool = True,
        attachments: list[dict[str, Any]] | None = None,
        managed_tools: list[dict[str, Any]] | None = None,
        approval: Any = None,
    ) -> str | None:
        """Run a blocking Claude Code turn and return the final response text."""
        return await self._run(
            model=model,
            system_message=system_message,
            prompt=prompt,
            mcp_config=mcp_config,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
            provider_session_id=provider_session_id,
            resume=resume,
            audit_context=audit_context,
            approve_permissions=approve_permissions,
            attachments=attachments,
            on_event=None,
            include_partial=False,
            approval=approval,
        )

    async def run_session_streaming(
        self,
        model: str,
        system_message: str,
        prompt: str,
        mcp_config: dict | None = None,
        on_event: Callable[[SessionEvent], None] | None = None,
        timeout: int = 600,
        idle_timeout: int = 300,
        reasoning_effort: str | None = None,
        provider_session_id: str | None = None,
        resume: bool = False,
        message_history: list[dict[str, Any]] | None = None,
        hooks: list[dict[str, Any]] | None = None,
        audit_context: dict[str, Any] | None = None,
        enable_config_discovery: bool = False,
        approve_permissions: bool = True,
        attachments: list[dict[str, Any]] | None = None,
        managed_tools: list[dict[str, Any]] | None = None,
        current_user_text: str | None = None,
        approval: Any = None,
    ) -> str | None:
        """Run a streaming Claude Code turn, emitting normalized events."""
        return await self._run(
            model=model,
            system_message=system_message,
            prompt=prompt,
            mcp_config=mcp_config,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
            provider_session_id=provider_session_id,
            resume=resume,
            audit_context=audit_context,
            approve_permissions=approve_permissions,
            attachments=attachments,
            on_event=on_event,
            include_partial=True,
            approval=approval,
        )

    async def _run(
        self,
        *,
        model: str,
        system_message: str,
        prompt: str,
        mcp_config: dict | None,
        timeout: int,
        reasoning_effort: str | None,
        provider_session_id: str | None,
        resume: bool,
        audit_context: dict[str, Any] | None,
        approve_permissions: bool,
        attachments: list[dict[str, Any]] | None,
        on_event: Callable[[SessionEvent], None] | None,
        include_partial: bool,
        approval: Any = None,
    ) -> str | None:
        if not _ensure_sdk():
            raise RuntimeError(
                "Claude Code engine requires the claude-agent-sdk package. "
                "Install with: pip install claude-agent-sdk"
            )

        def emit(event: SessionEvent) -> None:
            if on_event is not None:
                on_event(event)

        from lucent.llm.engine_injection import local_provider_for_backend

        backend = (audit_context or {}).get("engine_backend")
        native_env = {} if local_provider_for_backend(backend) else await self._native_env(
            audit_context
        )

        # A system prompt too large for one argv element goes to a file the CLI
        # reads at start-up. It must exist until the session ends, so it is
        # created here rather than inside `_build_options` and removed below.
        system_prompt_path: str | None = None
        if system_message and _system_prompt_exceeds_argv_budget(system_message):
            system_prompt_path = _write_system_prompt_file(system_message)
            logger.info(
                "System prompt is %d bytes (argv budget %d); passing it via "
                "--system-prompt-file",
                len(system_message.encode("utf-8")),
                SYSTEM_PROMPT_ARGV_MAX_BYTES,
            )

        text = _combine_prompt(prompt, attachments)
        state: dict[str, Any] = {
            "final": None,
            "error": None,
            # The SDK's ResultMessage declares ``result: str | None``; it can
            # omit the final text even when the assistant produced a complete
            # answer in AssistantMessage/TextBlock. Buffer every text block so
            # that answer is still returned instead of being emitted as an
            # event and then discarded. Without this, a correct short
            # completion became "finished without producing any text output".
            "assistant_text": [],
            # Streaming-only fallback: engines that deliver text as deltas but
            # never as a full AssistantMessage block.
            "stream_text": [],
        }

        try:
            options = self._build_options(
                model=model,
                system_message=system_message,
                mcp_config=mcp_config,
                reasoning_effort=reasoning_effort,
                approve_permissions=approve_permissions,
                provider_session_id=provider_session_id,
                resume=resume,
                audit_context=audit_context,
                include_partial=include_partial,
                native_env=native_env,
                approval=approval,
                system_prompt_path=system_prompt_path,
            )

            try:
                async for message in _query(prompt=text, options=options):
                    for event in self._map_message(message, state):
                        emit(event)
            except Exception as exc:
                if _is_argv_overflow(exc):
                    # A launch failure is not a model failure: the CLI never
                    # started, so no turn ran and no answer can exist. Record a
                    # named reason with the payload sizes so the review task's
                    # event names the cause instead of parking the request on
                    # an opaque Errno 7.
                    named = _argv_overflow_error(system_message, text, exc)
                    logger.error("%s", named, exc_info=True)
                    emit(SessionEvent(type=SessionEventType.ERROR, content=str(named)))
                    return None
                logger.warning("Claude Code session failed: %s", exc, exc_info=True)
                emit(SessionEvent(type=SessionEventType.ERROR, content=str(exc)))
                return None
        finally:
            if system_prompt_path:
                with contextlib.suppress(OSError):
                    os.unlink(system_prompt_path)

        if state["error"]:
            # Log the reason before returning. Callers that only see the return
            # value cannot tell an error from a genuinely empty session; the
            # streaming event already carries it, and this line keeps the
            # blocking path from being silent too.
            logger.warning("Claude Code session reported an error: %s", state["error"])
            # An erroring session may still have produced real assistant text
            # before it failed. Returning None would discard that work and make
            # it indistinguishable from an empty session. Keep the existing
            # None contract only when no assistant text was produced.
            return "".join(state["assistant_text"]).strip() or None
        if state["final"]:
            return state["final"]
        # ResultMessage.result was absent. Prefer full assistant blocks; fall
        # back to accumulated deltas for engines that only stream.
        assistant_text = "".join(state["assistant_text"]).strip()
        if assistant_text:
            return assistant_text
        return "".join(state["stream_text"]).strip() or None

    # ── message mapping ─────────────────────────────────────────────────────

    def _map_message(self, message: Any, state: dict[str, Any]) -> list[SessionEvent]:
        """Map one SDK message to zero or more normalized events."""
        cls = type(message).__name__
        events: list[SessionEvent] = []

        if cls == "AssistantMessage":
            for block in _attr(message, "content", []) or []:
                block_events = self._map_block(block)
                for event in block_events:
                    if event.type == SessionEventType.MESSAGE and event.content:
                        state.setdefault("assistant_text", []).append(event.content)
                events.extend(block_events)
            usage = normalize_token_usage(_attr(message, "usage"))
            if usage:
                events.append(SessionEvent(type=SessionEventType.USAGE, usage=usage))
            return events

        if cls == "StreamEvent":
            event = _attr(message, "event", {}) or {}
            if _attr(event, "type") == "content_block_delta":
                delta = _attr(event, "delta", {}) or {}
                if _attr(delta, "type") == "text_delta":
                    delta_text = _attr(delta, "text", "")
                    if delta_text:
                        state.setdefault("stream_text", []).append(delta_text)
                    events.append(
                        SessionEvent(
                            type=SessionEventType.MESSAGE_DELTA,
                            content=delta_text,
                        )
                    )
            return events

        if cls == "ResultMessage":
            result_text = _attr(message, "result")
            if result_text:
                state["final"] = result_text
            if _attr(message, "is_error"):
                # Read the diagnostic fields the SDK exposes on ResultMessage.
                # They used to be ignored, so the persisted reason was always
                # the uninformative "Claude Code reported an error".
                state["error"] = (
                    _result_error_detail(message)
                    or _as_text(result_text)
                    or "Claude Code reported an error"
                )
                events.append(SessionEvent(type=SessionEventType.ERROR, content=state["error"]))
            else:
                events.append(SessionEvent(type=SessionEventType.SESSION_IDLE))
            usage = normalize_token_usage(_attr(message, "usage"))
            if usage:
                events.append(SessionEvent(type=SessionEventType.USAGE, usage=usage))
            return events

        if cls in ("SystemMessage", "UserMessage", "ConversationResetMessage", "RateLimitEvent"):
            # System/notification traffic — surfaced as OTHER for visibility.
            return [SessionEvent(type=SessionEventType.OTHER, tool_name=cls)]

        return events

    def _map_block(self, block: Any) -> list[SessionEvent]:
        cls = type(block).__name__
        if cls == "TextBlock":
            return [SessionEvent(type=SessionEventType.MESSAGE, content=_attr(block, "text"))]
        if cls == "ThinkingBlock":
            return [
                SessionEvent(
                    type=SessionEventType.OTHER,
                    tool_name="_reasoning",
                    content=_attr(block, "thinking"),
                )
            ]
        if cls == "ToolUseBlock":
            tool_input = _attr(block, "input")
            content = None
            if tool_input is not None:
                try:
                    content = json.dumps(tool_input, default=str)
                except (TypeError, ValueError):
                    content = str(tool_input)
            return [
                SessionEvent(
                    type=SessionEventType.TOOL_CALL,
                    tool_name=_attr(block, "name"),
                    tool_input=tool_input if isinstance(tool_input, dict) else None,
                    content=content,
                )
            ]
        if cls == "ToolResultBlock":
            return [
                SessionEvent(
                    type=SessionEventType.TOOL_RESULT,
                    tool_name=None,
                    tool_output=_as_text(_attr(block, "content")),
                )
            ]
        return []

    async def cleanup(self) -> None:
        """No persistent resources — each turn opens and closes its own session."""
        return None


def _combine_prompt(prompt: str, attachments: list[dict[str, Any]] | None) -> str:
    """Inline text documents into the prompt (Claude Code reads images natively)."""
    if attachments:
        from lucent.llm.attachments import inline_text_documents

        return inline_text_documents(prompt, attachments)
    return prompt
