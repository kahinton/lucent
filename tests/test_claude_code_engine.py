"""Unit tests for the Claude Code engine (SDK faked)."""

from __future__ import annotations

import errno
import logging
import os

import pytest

from lucent.llm import claude_code_engine as cce
from lucent.llm.engine import SessionEventType

# ── fake SDK message types (names must match the ones the engine switches on) ──


class TextBlock:
    def __init__(self, text):
        self.text = text


class ThinkingBlock:
    def __init__(self, thinking):
        self.thinking = thinking


class ToolUseBlock:
    def __init__(self, id, name, input):
        self.id = id
        self.name = name
        self.input = input


class ToolResultBlock:
    def __init__(self, tool_use_id, content):
        self.tool_use_id = tool_use_id
        self.content = content


class AssistantMessage:
    def __init__(self, content, usage=None):
        self.content = content
        self.usage = usage


class StreamEvent:
    def __init__(self, event):
        self.event = event


class ResultMessage:
    # Mirrors claude_agent_sdk.types.ResultMessage: result is str | None and the
    # diagnostic fields are optional, so a failing session can carry no result.
    def __init__(
        self,
        result=None,
        is_error=False,
        usage=None,
        errors=None,
        api_error_status=None,
        terminal_reason=None,
    ):
        self.result = result
        self.is_error = is_error
        self.usage = usage
        self.errors = errors
        self.api_error_status = api_error_status
        self.terminal_reason = terminal_reason


class SystemMessage:
    def __init__(self, data=None):
        self.data = data


class _FakeOptions:
    instances: list["_FakeOptions"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeOptions.instances.append(self)


@pytest.fixture
def fake_sdk(monkeypatch):
    _FakeOptions.instances.clear()
    monkeypatch.setattr(cce, "_sdk_available", True)
    monkeypatch.setattr(cce, "_ClaudeAgentOptions", _FakeOptions)
    return _FakeOptions


def _install_query(monkeypatch, messages):
    async def _query(*, prompt, options=None):
        for m in messages:
            yield m

    monkeypatch.setattr(cce, "_query", _query)


async def test_text_block_and_result_final(fake_sdk, monkeypatch):
    _install_query(
        monkeypatch,
        [
            AssistantMessage([TextBlock("Hello "), TextBlock("world")]),
            ResultMessage(result="Hello world"),
        ],
    )
    events = []
    engine = cce.ClaudeCodeEngine()
    result = await engine.run_session_streaming(
        model="claude-sonnet-4.5", system_message="sys", prompt="hi", on_event=events.append
    )
    assert result == "Hello world"
    assert any(e.type == SessionEventType.MESSAGE and e.content == "Hello " for e in events)
    assert SessionEventType.SESSION_IDLE in [e.type for e in events]


async def test_tool_use_and_result_blocks(fake_sdk, monkeypatch):
    _install_query(
        monkeypatch,
        [
            AssistantMessage(
                [
                    ToolUseBlock("t1", "Read", {"path": "/x"}),
                    ToolResultBlock("t1", [{"type": "text", "text": "file body"}]),
                ]
            ),
            ResultMessage(result="done"),
        ],
    )
    events = []
    engine = cce.ClaudeCodeEngine()
    await engine.run_session_streaming(
        model="claude-sonnet-4.5", system_message="", prompt="hi", on_event=events.append
    )
    tool_calls = [e for e in events if e.type == SessionEventType.TOOL_CALL]
    tool_results = [e for e in events if e.type == SessionEventType.TOOL_RESULT]
    assert tool_calls and tool_calls[0].tool_name == "Read"
    assert tool_calls[0].tool_input == {"path": "/x"}
    assert tool_results and tool_results[0].tool_output == "file body"


async def test_thinking_block_is_reasoning(fake_sdk, monkeypatch):
    _install_query(
        monkeypatch, [AssistantMessage([ThinkingBlock("hmm")]), ResultMessage(result="ok")]
    )
    events = []
    engine = cce.ClaudeCodeEngine()
    await engine.run_session_streaming(
        model="m", system_message="", prompt="hi", on_event=events.append
    )
    reasoning = [e for e in events if e.type == SessionEventType.OTHER]
    assert reasoning and reasoning[0].tool_name == "_reasoning"


async def test_local_provider_injection_sets_anthropic_base_url(fake_sdk, monkeypatch):
    _install_query(monkeypatch, [ResultMessage(result="ok")])
    engine = cce.ClaudeCodeEngine()
    backend = {
        "engine": "claude_code",
        "provider": "ollama",
        "config": {"base_url": "http://host:11434"},
    }
    await engine.run_session(
        model="deepseek",
        system_message="",
        prompt="hi",
        audit_context={"engine_backend": backend},
    )
    opts = fake_sdk.instances[-1].kwargs
    assert opts["env"]["ANTHROPIC_BASE_URL"] == "http://host:11434"
    assert opts["env"]["ANTHROPIC_AUTH_TOKEN"] == "ollama"


async def test_mcp_config_translated_to_claude_shape(fake_sdk, monkeypatch):
    _install_query(monkeypatch, [ResultMessage(result="ok")])
    engine = cce.ClaudeCodeEngine()
    mcp = {
        "memory-server": {
            "type": "http",
            "url": "http://mcp",
            "headers": {"A": "b"},
            "internal": True,
        },
        "npx-thing": {"type": "stdio", "command": "npx", "args": ["-y", "x"], "env": {"K": "v"}},
    }
    await engine.run_session(model="m", system_message="", prompt="hi", mcp_config=mcp)
    servers = fake_sdk.instances[-1].kwargs["mcp_servers"]
    assert servers["memory-server"] == {"type": "http", "url": "http://mcp", "headers": {"A": "b"}}
    assert servers["npx-thing"] == {
        "type": "stdio",
        "command": "npx",
        "args": ["-y", "x"],
        "env": {"K": "v"},
    }


async def test_permission_mode_mapping(fake_sdk, monkeypatch):
    _install_query(monkeypatch, [ResultMessage(result="ok")])
    engine = cce.ClaudeCodeEngine()
    await engine.run_session(model="m", system_message="", prompt="hi", approve_permissions=False)
    assert fake_sdk.instances[-1].kwargs["permission_mode"] == "default"
    await engine.run_session(model="m", system_message="", prompt="hi", approve_permissions=True)
    assert fake_sdk.instances[-1].kwargs["permission_mode"] == "acceptEdits"


async def test_session_id_and_resume_wiring(fake_sdk, monkeypatch):
    _install_query(monkeypatch, [ResultMessage(result="ok")])
    engine = cce.ClaudeCodeEngine()
    await engine.run_session(model="m", system_message="", prompt="hi", provider_session_id="s1")
    assert fake_sdk.instances[-1].kwargs["session_id"] == "s1"
    await engine.run_session(
        model="m", system_message="", prompt="hi", provider_session_id="s1", resume=True
    )
    assert fake_sdk.instances[-1].kwargs["resume"] == "s1"


async def test_stream_event_delta(fake_sdk, monkeypatch):
    _install_query(
        monkeypatch,
        [
            StreamEvent(
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "chunk"}}
            ),
            ResultMessage(result="chunk"),
        ],
    )
    events = []
    engine = cce.ClaudeCodeEngine()
    await engine.run_session_streaming(
        model="m", system_message="", prompt="hi", on_event=events.append
    )
    deltas = [e for e in events if e.type == SessionEventType.MESSAGE_DELTA]
    assert deltas and deltas[0].content == "chunk"


async def test_error_result_returns_none(fake_sdk, monkeypatch):
    _install_query(monkeypatch, [ResultMessage(result="bad", is_error=True)])
    engine = cce.ClaudeCodeEngine()
    result = await engine.run_session(model="m", system_message="", prompt="hi")
    assert result is None


async def test_result_none_falls_back_to_assistant_text(fake_sdk, monkeypatch):
    """FAIL-BEFORE: ``state["final"]`` was assigned only from
    ``ResultMessage.result``. With ``result=None`` it stayed None, so the real
    78-char assistant answer was emitted as an event and then discarded and the
    session was reported empty (RCA reproduction B).
    """
    answer = "The required tests already exist in the tree and all 13 pass; no changes made."
    _install_query(
        monkeypatch,
        [
            AssistantMessage([TextBlock(answer)]),
            ResultMessage(result=None),
        ],
    )
    events = []
    engine = cce.ClaudeCodeEngine()
    result = await engine.run_session_streaming(
        model="m", system_message="", prompt="hi", on_event=events.append
    )
    assert result == answer
    # The answer is still emitted as an event, exactly as before.
    assert any(e.type == SessionEventType.MESSAGE and e.content == answer for e in events)


async def test_error_result_with_assistant_text_returns_text_and_reason(
    fake_sdk, monkeypatch, caplog
):
    """FAIL-BEFORE: ``if state["error"]: return None`` threw away assistant text
    produced before the failure and propagated no reason at all, so a session
    that did real work was indistinguishable from an empty one (RCA repro C).
    """
    partial = "partial analysis produced before the failure"
    _install_query(
        monkeypatch,
        [
            AssistantMessage([TextBlock(partial)]),
            ResultMessage(
                result=None,
                is_error=True,
                errors=["max turns reached"],
                terminal_reason="error_max_turns",
            ),
        ],
    )
    events = []
    engine = cce.ClaudeCodeEngine()
    with caplog.at_level(logging.WARNING):
        result = await engine.run_session_streaming(
            model="m", system_message="", prompt="hi", on_event=events.append
        )
    assert result == partial
    # The reason is surfaced to streaming callers as an ERROR event ...
    error_events = [e for e in events if e.type == SessionEventType.ERROR]
    assert error_events and "terminal_reason=error_max_turns" in error_events[0].content
    assert "max turns reached" in error_events[0].content
    # ... and to blocking callers, who only see the return value, via the log.
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "terminal_reason=error_max_turns" in logged


async def test_genuinely_empty_session_still_returns_none(fake_sdk, monkeypatch):
    """No assistant text and no result stays empty — the fallback must not
    invent output."""
    _install_query(monkeypatch, [ResultMessage(result=None)])
    engine = cce.ClaudeCodeEngine()
    result = await engine.run_session(model="m", system_message="", prompt="hi")
    assert result is None


def test_engine_name():
    assert cce.ClaudeCodeEngine().name == "claude_code"


# ── native provider credential wiring ────────────────────────────────────────


async def test_native_env_reads_provider_credential(monkeypatch):
    import lucent.model_discovery as md

    async def _fake(provider, *, org_id=None):
        return "sk-ant" if provider == "anthropic" else ""

    monkeypatch.setattr(md, "resolve_provider_credential", _fake)
    env = await cce.ClaudeCodeEngine()._native_env({"organization_id": "o1"})
    assert env == {"ANTHROPIC_API_KEY": "sk-ant"}


def _native_options(monkeypatch_engine, audit_context, native_env):
    return monkeypatch_engine._build_options(
        model="m",
        system_message="",
        mcp_config=None,
        reasoning_effort=None,
        approve_permissions=True,
        provider_session_id=None,
        resume=False,
        audit_context=audit_context,
        include_partial=False,
        native_env=native_env,
    )


def test_build_options_applies_native_env_when_not_local(fake_sdk):
    opts = _native_options(cce.ClaudeCodeEngine(), None, {"ANTHROPIC_API_KEY": "k"})
    assert opts.kwargs["env"]["ANTHROPIC_API_KEY"] == "k"


def test_build_options_ignores_native_env_for_local_backend(fake_sdk):
    backend = {"engine": "claude_code", "provider": "ollama", "config": {"base_url": "http://h:11434"}}
    opts = _native_options(
        cce.ClaudeCodeEngine(),
        {"engine_backend": backend},
        {"ANTHROPIC_API_KEY": "should-not-win"},
    )
    env = opts.kwargs["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://h:11434"
    assert env["ANTHROPIC_API_KEY"] == ""


# ── system prompt transport (argv vs file) ───────────────────────────────────

_LARGE_TASK_OUTPUT = "TASK OUTPUT: " + ("x" * 200_000)


async def test_large_system_prompt_is_not_routed_through_argv(fake_sdk, monkeypatch):
    """A review prompt carrying every task output must not become an argv element.

    The SDK forwards a string ``system_prompt`` as ``--system-prompt <text>``.
    Linux caps one argv element at MAX_ARG_STRLEN (128 KiB), which is exactly the
    failure that stopped the review for request b7f1c593 with
    ``[Errno 7] Argument list too long`` before the CLI process started.
    """
    seen: dict = {}

    async def _query(*, prompt, options=None):
        # Read the prompt while the session is live: this is when the CLI would
        # read the file, so it also proves the file outlives `_build_options`.
        spec = options.kwargs["system_prompt"]
        seen["spec"] = spec
        seen["options_kwargs"] = options.kwargs
        seen["path"] = spec["path"] if isinstance(spec, dict) else None
        if seen["path"]:
            seen["content_at_start"] = open(seen["path"], encoding="utf-8").read()
        yield ResultMessage(result="ok")

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()
    await engine.run_session(
        model="m", system_message=_LARGE_TASK_OUTPUT, prompt="Execute this task"
    )

    spec = seen["spec"]
    assert isinstance(spec, dict) and spec["type"] == "file"
    # The only thing argv carries is a short path, not the 200k-char prompt.
    assert len(seen["path"].encode("utf-8")) < 4096
    # No other option value can become an over-limit argv element either.
    for value in seen["options_kwargs"].values():
        if isinstance(value, str):
            assert len(value.encode("utf-8")) < 128 * 1024
    assert len(_LARGE_TASK_OUTPUT.encode("utf-8")) > 128 * 1024
    # No truncation: the file the CLI reads is the prompt, byte for byte.
    assert seen["content_at_start"] == _LARGE_TASK_OUTPUT
    assert len(seen["content_at_start"]) == len(_LARGE_TASK_OUTPUT)
    # Cleaned up once the session ended.
    assert not os.path.exists(seen["path"])


async def test_system_prompt_file_threshold_is_argv_safe(fake_sdk, monkeypatch):
    """The inline/file boundary stays below the platform per-argument limit."""
    assert cce.SYSTEM_PROMPT_ARGV_MAX_BYTES < 128 * 1024

    seen: dict = {}

    async def _query(*, prompt, options=None):
        seen["spec"] = options.kwargs["system_prompt"]
        yield ResultMessage(result="ok")

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()

    at_budget = "y" * cce.SYSTEM_PROMPT_ARGV_MAX_BYTES
    await engine.run_session(model="m", system_message=at_budget, prompt="hi")
    assert seen["spec"] == at_budget

    over_budget = "y" * (cce.SYSTEM_PROMPT_ARGV_MAX_BYTES + 1)
    await engine.run_session(model="m", system_message=over_budget, prompt="hi")
    assert isinstance(seen["spec"], dict) and seen["spec"]["type"] == "file"


async def test_small_system_prompt_stays_inline(fake_sdk, monkeypatch):
    """Small-prompt regression: the existing argv path is unchanged."""
    seen: dict = {}

    async def _query(*, prompt, options=None):
        seen["spec"] = options.kwargs["system_prompt"]
        yield ResultMessage(result="ok")

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()
    await engine.run_session(model="m", system_message="short system", prompt="hi")

    assert seen["spec"] == "short system"


async def test_system_prompt_file_removed_when_session_raises(fake_sdk, monkeypatch):
    """A failing session must not leak the temp prompt file."""
    paths: list[str] = []

    async def _query(*, prompt, options=None):
        spec = options.kwargs["system_prompt"]
        paths.append(spec["path"])
        raise RuntimeError("provider died")
        yield  # pragma: no cover

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()
    result = await engine.run_session(
        model="m", system_message=_LARGE_TASK_OUTPUT, prompt="hi"
    )

    assert result is None
    assert paths and not os.path.exists(paths[0])


# ── launch failure (E2BIG) is named, never an opaque Errno 7 ────────────────

#: A review prompt whose task outputs total more than the measured per-argument
#: limit (131071 bytes on this platform). Well over d0434836's 41529-char task
#: output, which the review embeds alongside the agent definition and context.
_REVIEW_SIZED_PROMPT = "TASK OUTPUT: " + ("x" * 200_000)


async def test_argv_overflow_launch_failure_is_named_and_actionable(
    fake_sdk, monkeypatch
):
    """A launch failure must carry a named reason and the payload sizes.

    Failing-first: before this path, the error event content was only the raw
    ``OSError``/SDK text (``Argument list too long``), which leaves the review
    request parked on ``no_recorded_decision`` with no actionable cause.
    """
    errors: list = []

    async def _query(*, prompt, options=None):
        raise OSError(errno.E2BIG, "Argument list too long")
        yield  # pragma: no cover

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()
    result = await engine.run_session_streaming(
        model="m",
        system_message=_REVIEW_SIZED_PROMPT,
        prompt="Execute this task",
        on_event=lambda event: (
            errors.append(event.content)
            if event.type == SessionEventType.ERROR
            else None
        ),
    )

    assert result is None
    assert errors
    message = errors[-1]
    # Named, with the bound and both payload sizes — not just "Errno 7".
    assert "could not start" in message.lower()
    assert "E2BIG" in message
    assert str(cce.ARGV_PER_ELEMENT_LIMIT_BYTES) in message
    assert str(len(_REVIEW_SIZED_PROMPT.encode("utf-8"))) in message
    assert str(len("Execute this task".encode("utf-8"))) in message
    # The original OS text is preserved so the event is still searchable.
    assert "Argument list too long" in message


async def test_argv_overflow_detected_through_sdk_connection_wrapper(
    fake_sdk, monkeypatch
):
    """The SDK wraps E2BIG in CLIConnectionError; detection must see through it."""

    class CLIConnectionError(Exception):
        pass

    errors: list = []

    async def _query(*, prompt, options=None):
        raise CLIConnectionError(
            "Failed to start Claude Code: [Errno 7] Argument list too long: "
            "'/usr/local/lib/python3.12/site-packages/claude_agent_sdk/"
            "_bundled/claude'"
        )
        yield  # pragma: no cover

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()
    await engine.run_session_streaming(
        model="m",
        system_message=_REVIEW_SIZED_PROMPT,
        prompt="Execute this task",
        on_event=lambda event: (
            errors.append(event.content)
            if event.type == SessionEventType.ERROR
            else None
        ),
    )

    assert errors
    assert "E2BIG" in errors[-1]
    assert "could not start" in errors[-1].lower()


async def test_review_sized_prompt_is_delivered_out_of_band(
    fake_sdk, monkeypatch
):
    """A review-sized system prompt never becomes an over-limit argv element.

    This is the regression guard for the out-of-band transport: the SDK is
    handed a ``--system-prompt-file`` spec and a short path, so the composed
    prompt cannot exceed the per-argument limit. The task prompt travels on
    stdin and must not appear among the SDK options at all.
    """
    seen: dict = {}

    async def _query(*, prompt, options=None):
        seen["kwargs"] = options.kwargs
        spec = options.kwargs["system_prompt"]
        seen["prompt_spec"] = spec
        seen["path"] = spec["path"] if isinstance(spec, dict) else None
        yield ResultMessage(result="ok")

    monkeypatch.setattr(cce, "_query", _query)
    engine = cce.ClaudeCodeEngine()
    await engine.run_session(
        model="m",
        system_message=_REVIEW_SIZED_PROMPT,
        prompt="Execute this task",
    )

    assert isinstance(seen["prompt_spec"], dict)
    assert seen["prompt_spec"]["type"] == "file"
    assert len(seen["path"].encode("utf-8")) < cce.ARGV_PER_ELEMENT_LIMIT_BYTES
    for value in seen["kwargs"].values():
        if isinstance(value, str):
            assert len(value.encode("utf-8")) < cce.ARGV_PER_ELEMENT_LIMIT_BYTES
    # The full prompt is not an SDK option (it is written to stdin).
    assert "Execute this task" not in seen["kwargs"].values()

