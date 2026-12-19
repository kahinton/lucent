"""Tests for the LLM engine abstraction layer."""

import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lucent.llm.engine import SessionEvent, SessionEventType
from lucent.llm.factory import get_engine, get_engine_for_model, get_engine_name, reset_engine


class TestSessionEvent:
    def test_event_creation(self):
        event = SessionEvent(type=SessionEventType.MESSAGE, content="Hello")
        assert event.type == SessionEventType.MESSAGE
        assert event.content == "Hello"

    def test_event_types(self):
        assert SessionEventType.MESSAGE.value == "assistant.message"
        assert SessionEventType.TOOL_CALL.value == "tool.call"
        assert SessionEventType.USAGE.value == "usage"
        assert SessionEventType.SESSION_IDLE.value == "session.idle"
        assert SessionEventType.ERROR.value == "error"


class TestTokenUsageNormalization:
    def test_normalizes_copilot_style_usage(self):
        from lucent.llm.token_usage import normalize_token_usage

        usage = normalize_token_usage(
            SimpleNamespace(
                input_tokens=101,
                output_tokens=29,
                cache_read_tokens=17,
                cache_write_tokens=3,
                reasoning_tokens=11,
                provider_call_id="call-1",
                model="provider-model",
            )
        )

        assert usage == {
            "input_tokens": 101,
            "output_tokens": 29,
            "cache_read_tokens": 17,
            "cache_write_tokens": 3,
            "reasoning_tokens": 11,
            "provider_call_id": "call-1",
            "provider_metadata": {"provider_model": "provider-model"},
        }

    def test_normalizes_langchain_usage_metadata(self):
        from lucent.llm.token_usage import normalize_token_usage

        usage = normalize_token_usage(
            {
                "input_tokens": 101,
                "output_tokens": 29,
                "input_token_details": {"cache_read": 17, "cache_creation": 3},
                "output_token_details": {"reasoning": 11},
            }
        )

        assert usage == {
            "input_tokens": 101,
            "output_tokens": 29,
            "cache_read_tokens": 17,
            "cache_write_tokens": 3,
            "reasoning_tokens": 11,
            "provider_call_id": None,
            "provider_metadata": {},
        }

    def test_normalizes_common_provider_cache_aliases(self):
        from lucent.llm.token_usage import normalize_token_usage

        usage = normalize_token_usage(
            {
                "input_tokens": 101,
                "output_tokens": 29,
                "cache_read_input_tokens": 17,
                "cache_creation_input_tokens": 3,
            }
        )

        assert usage["cache_read_tokens"] == 17
        assert usage["cache_write_tokens"] == 3

    def test_ignores_unreported_usage(self):
        from lucent.llm.token_usage import normalize_token_usage

        assert normalize_token_usage({}) is None


class TestEngineFactory:
    def setup_method(self):
        reset_engine()

    def teardown_method(self):
        reset_engine()

    def test_default_engine_is_langchain(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LUCENT_LLM_ENGINE", None)
            reset_engine()
            assert get_engine_name() == "langchain"
            engine = get_engine()
            assert engine.name == "langchain"

    def test_copilot_engine_explicit(self):
        with patch.dict(os.environ, {"LUCENT_LLM_ENGINE": "copilot"}):
            reset_engine()
            engine = get_engine()
            assert engine.name == "copilot"

    def test_langchain_engine(self):
        with patch.dict(os.environ, {"LUCENT_LLM_ENGINE": "langchain"}):
            reset_engine()
            engine = get_engine()
            assert engine.name == "langchain"

    def test_invalid_engine_raises(self):
        with patch("lucent.llm.factory.get_engine_name", return_value="invalid"):
            reset_engine()
            with pytest.raises(ValueError, match="Unknown LLM engine"):
                get_engine()

    def test_singleton_behavior(self):
        reset_engine()
        e1 = get_engine()
        e2 = get_engine()
        assert e1 is e2

    def test_reset_clears_singleton(self):
        reset_engine()
        e1 = get_engine()
        reset_engine()
        e2 = get_engine()
        assert e1 is not e2


class TestCopilotEngine:
    def test_name(self):
        from lucent.llm.copilot_engine import CopilotEngine

        engine = CopilotEngine()
        assert engine.name == "copilot"

    def test_sdk_1_client_uses_stdio_runtime_connection(self, monkeypatch):
        from lucent.llm import copilot_engine

        captured = {}

        class FakeConnection:
            def __init__(self, **kwargs):
                captured["connection"] = kwargs

        class FakeClient:
            def __init__(self, **kwargs):
                captured["client"] = kwargs

        monkeypatch.setattr(copilot_engine, "_sdk_available", True)
        monkeypatch.setattr(copilot_engine, "_StdioRuntimeConnection", FakeConnection)
        monkeypatch.setattr(copilot_engine, "_CopilotClient", FakeClient)
        monkeypatch.setattr(copilot_engine, "resolve_copilot_cli_path", lambda: "/cli")

        client = copilot_engine.create_copilot_client(
            github_token="token",
            log_level="debug",
        )

        assert isinstance(client, FakeClient)
        assert captured["connection"] == {"path": "/cli"}
        assert isinstance(captured["client"]["connection"], FakeConnection)
        assert captured["client"]["log_level"] == "debug"
        assert captured["client"]["github_token"] == "token"

    @pytest.mark.asyncio
    async def test_cleanup_is_noop(self):
        from lucent.llm.copilot_engine import CopilotEngine

        engine = CopilotEngine()
        await engine.cleanup()  # Should not raise

    @pytest.mark.asyncio
    async def test_provider_github_token_uses_system_managed_provider_secret(self, monkeypatch):
        from lucent.llm.copilot_engine import CopilotEngine

        captured = {}

        class FakeSecretProvider:
            async def get(self, key, scope):
                captured["secret_key"] = key
                captured["scope"] = scope
                return "saved-copilot-token"

        monkeypatch.setattr("lucent.secrets.SecretRegistry.get", lambda: FakeSecretProvider())

        engine = CopilotEngine(github_token="env-token")
        token = await engine._provider_github_token({"organization_id": "org-123"})

        assert token == "saved-copilot-token"
        assert captured["secret_key"] == "model_providers.copilot.github_token"
        assert captured["scope"].organization_id == "org-123"
        assert captured["scope"].system_managed is True

    def test_enable_config_discovery_session_kwarg(self):
        from lucent.llm.copilot_engine import CopilotEngine

        engine = CopilotEngine()
        kwargs = engine._make_session_kwargs(
            "claude-opus-4.7",
            "system",
            {},
            enable_config_discovery=True,
        )

        assert kwargs["enable_config_discovery"] is True

    @pytest.mark.asyncio
    async def test_streaming_ignores_empty_sdk_text_events(self, monkeypatch):
        from lucent.llm import copilot_engine

        callback = None

        class FakeSession:
            def on(self, handler):
                nonlocal callback
                callback = handler

            async def send(self, _prompt, **_kwargs):
                def emit(event_type, content=None):
                    callback(
                        SimpleNamespace(
                            type=SimpleNamespace(value=event_type),
                            data=SimpleNamespace(content=content),
                        )
                    )

                emit("assistant.message", None)
                emit("assistant.message_delta", None)
                emit("assistant.reasoning", "")
                emit("assistant.message", "I have access to Lucent tools.")
                emit("session.idle")

            async def disconnect(self):
                return None

        class FakeClient:
            async def start(self):
                return None

            async def create_session(self, **_kwargs):
                return FakeSession()

            async def stop(self):
                return None

        async def fake_provider_github_token(_context=None):
            return None

        engine = copilot_engine.CopilotEngine()
        monkeypatch.setattr(copilot_engine, "_sdk_available", True)
        monkeypatch.setattr(engine, "_make_client", lambda _token=None: FakeClient())
        monkeypatch.setattr(engine, "_provider_github_token", fake_provider_github_token)

        events = []
        result = await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="list tools",
            on_event=events.append,
        )

        assert result == "I have access to Lucent tools."
        assert [(event.type, event.content) for event in events] == [
            (SessionEventType.MESSAGE, "I have access to Lucent tools."),
            (SessionEventType.SESSION_IDLE, None),
        ]

    @pytest.mark.asyncio
    async def test_streaming_partial_response_without_completion_emits_error(self, monkeypatch):
        from lucent.llm import copilot_engine

        callback = None

        class FakeSession:
            def on(self, handler):
                nonlocal callback
                callback = handler

            async def send(self, _prompt, **_kwargs):
                callback(
                    SimpleNamespace(
                        type=SimpleNamespace(value="assistant.message"),
                        data=SimpleNamespace(content="partial response"),
                    )
                )

            async def disconnect(self):
                return None

        class FakeClient:
            async def start(self):
                return None

            async def create_session(self, **_kwargs):
                return FakeSession()

            async def stop(self):
                return None

        async def fake_provider_github_token(_context=None):
            return None

        engine = copilot_engine.CopilotEngine()
        monkeypatch.setattr(copilot_engine, "_sdk_available", True)
        monkeypatch.setattr(engine, "_make_client", lambda _token=None: FakeClient())
        monkeypatch.setattr(engine, "_provider_github_token", fake_provider_github_token)

        events = []
        result = await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="prompt",
            idle_timeout=0,
            on_event=events.append,
        )

        assert result == "partial response"
        assert events[-1].type == SessionEventType.ERROR
        assert "idle timeout" in (events[-1].content or "")
        assert all(event.type != SessionEventType.SESSION_IDLE for event in events)

    @pytest.mark.asyncio
    async def test_streaming_emits_provider_reported_usage(self, monkeypatch):
        from lucent.llm import copilot_engine

        callback = None

        class FakeSession:
            def on(self, handler):
                nonlocal callback
                callback = handler

            async def send(self, _prompt, **_kwargs):
                callback(
                    SimpleNamespace(
                        type=SimpleNamespace(value="assistant.usage"),
                        data=SimpleNamespace(
                            input_tokens=101,
                            output_tokens=29,
                            cache_read_tokens=17,
                            cache_write_tokens=3,
                            reasoning_tokens=11,
                            provider_call_id="call-1",
                            model="provider-model",
                        ),
                    )
                )
                callback(
                    SimpleNamespace(
                        type=SimpleNamespace(value="session.idle"),
                        data=SimpleNamespace(),
                    )
                )

            async def disconnect(self):
                return None

        class FakeClient:
            async def start(self):
                return None

            async def create_session(self, **_kwargs):
                return FakeSession()

            async def stop(self):
                return None

        async def fake_provider_github_token(_context=None):
            return None

        engine = copilot_engine.CopilotEngine()
        monkeypatch.setattr(copilot_engine, "_sdk_available", True)
        monkeypatch.setattr(engine, "_make_client", lambda _token=None: FakeClient())
        monkeypatch.setattr(engine, "_provider_github_token", fake_provider_github_token)

        events = []
        await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="prompt",
            on_event=events.append,
        )

        assert events[0].type == SessionEventType.USAGE
        assert events[0].usage and events[0].usage["input_tokens"] == 101
        assert events[0].usage["provider_call_id"] == "call-1"

    def test_copilot_compaction_token_payload_compat(self):
        pytest.importorskip("copilot.generated.session_events")
        import copilot.generated.session_events as session_events

        from lucent.llm import copilot_engine

        copilot_engine._session_event_compat_installed = False
        copilot_engine._install_copilot_session_event_compat()

        compaction_cls = getattr(session_events, "CompactionTokensUsed", None) or getattr(
            session_events,
            "CompactionCompleteCompactionTokensUsed",
        )
        parsed = compaction_cls.from_dict({"inputTokens": "42", "outputTokens": 7})

        assert getattr(parsed, "cached_input", getattr(parsed, "cache_read_tokens", None)) == 0.0
        assert getattr(parsed, "input", getattr(parsed, "input_tokens", None)) == 42.0
        assert getattr(parsed, "output", getattr(parsed, "output_tokens", None)) == 7.0

    def test_copilot_ping_response_uses_native_datetime(self):
        pytest.importorskip("copilot.client")
        from copilot.client import PingResponse

        from lucent.llm import copilot_engine

        copilot_engine._session_event_compat_installed = False
        copilot_engine._install_copilot_session_event_compat()

        parsed = PingResponse.from_dict(
            {
                "message": "pong: lucent",
                "timestamp": "2026-05-29T13:04:15.613Z",
                "protocolVersion": 1,
            }
        )

        assert parsed.message == "pong: lucent"
        assert parsed.timestamp == datetime(
            2026, 5, 29, 13, 4, 15, 613000, tzinfo=timezone.utc
        )
        assert parsed.protocol_version == 1


class TestLangChainEngine:
    def test_name(self):
        from lucent.llm.langchain_engine import LangChainEngine

        engine = LangChainEngine()
        assert engine.name == "langchain"

    @pytest.mark.asyncio
    async def test_ollama_reasoning_effort_uses_chat_ollama_reasoning_option(
        self, monkeypatch
    ):
        from langchain import chat_models

        from lucent.llm import langchain_engine

        captured = {}

        def fake_init_chat_model(model, **kwargs):
            captured["model"] = model
            captured["kwargs"] = kwargs
            return object()

        monkeypatch.setattr(chat_models, "init_chat_model", fake_init_chat_model)
        monkeypatch.setenv("OLLAMA_HOST", "http://ollama.example:11434")
        langchain_engine.register_model(
            "ollama-thinking-test", "ollama", "qwen-thinking:4b", "langchain"
        )
        try:
            await langchain_engine._get_chat_model(
                "ollama-thinking-test", reasoning_effort="high"
            )
        finally:
            langchain_engine.clear_runtime_model_registry()

        assert captured["model"] == "qwen-thinking:4b"
        assert captured["kwargs"]["model_provider"] == "ollama"
        assert captured["kwargs"]["reasoning"] == "high"
        assert captured["kwargs"]["base_url"] == "http://ollama.example:11434"

    @pytest.mark.asyncio
    async def test_cleanup_is_noop(self):
        from lucent.llm.langchain_engine import LangChainEngine

        engine = LangChainEngine()
        await engine.cleanup()  # Should not raise

    @pytest.mark.asyncio
    async def test_streaming_emits_deltas(self, monkeypatch):
        from langchain_core.messages import AIMessageChunk

        from lucent.llm import langchain_engine
        from lucent.llm.engine import SessionEventType
        from lucent.llm.langchain_engine import LangChainEngine

        class FakeChatModel:
            def bind_tools(self, schemas):
                return self

            async def astream(self, messages):
                yield AIMessageChunk(content="hello ")
                yield AIMessageChunk(content="locally")

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)

        events = []
        result = await LangChainEngine().run_session_streaming(
            model="muse-glimmer:latest",
            system_message="sys",
            prompt="hi",
            mcp_config=None,
            on_event=events.append,
            timeout=10,
            idle_timeout=1,
            approve_permissions=False,
        )

        assert result == "hello locally"
        assert [
            event.content
            for event in events
            if event.type == SessionEventType.MESSAGE_DELTA
        ] == ["hello ", "locally"]
        assert events[-1].type == SessionEventType.SESSION_IDLE

    @pytest.mark.asyncio
    async def test_streaming_reports_idle_timeout(self, monkeypatch):
        import asyncio

        from lucent.llm import langchain_engine
        from lucent.llm.engine import SessionEventType
        from lucent.llm.langchain_engine import LangChainEngine

        class FakeChatModel:
            def bind_tools(self, schemas):
                return self

            async def astream(self, messages):
                await asyncio.sleep(0.05)
                if False:
                    yield

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)

        events = []
        result = await LangChainEngine().run_session_streaming(
            model="muse-glimmer:latest",
            system_message="sys",
            prompt="hi",
            mcp_config=None,
            on_event=events.append,
            timeout=1,
            idle_timeout=0.01,
            approve_permissions=False,
        )

        assert result is None
        errors = [event.content for event in events if event.type == SessionEventType.ERROR]
        assert errors == ["LangChain stream idle timeout after 0.01s of inactivity"]

    @pytest.mark.asyncio
    async def test_bridge_cleanup_failure_does_not_discard_the_response(
        self, monkeypatch
    ):
        """Transport teardown must never cost the person their answer.

        anyio's task groups raise ``BaseExceptionGroup``, which is *not* an
        ``Exception``. An unguarded bridge close therefore escaped the engine's
        ``except Exception`` handler, discarding a reply the model had already
        produced — the turn rendered empty and nothing was persisted. Live
        reproduction (2026-10-29): every chat turn lost its assistant message
        once the MCP transport was torn down after a tool call.
        """
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        class FakeChatModel:
            def bind_tools(self, _schemas):
                return self

            async def astream(self, _messages):
                yield AIMessage(content="the answer")

        class ExplodingBridge:
            async def call_tool(self, _name, _arguments):  # pragma: no cover
                return "unused"

            async def close(self):
                # The exact shape anyio raises when a cancel scope is exited from
                # a different task than it was entered in.
                raise BaseExceptionGroup(
                    "unhandled errors in a TaskGroup",
                    [RuntimeError("Attempted to exit cancel scope in a different task")],
                )

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)
        engine = LangChainEngine()

        async def fake_create_bridges_with_bridge(*_args, **_kwargs):
            return [ExplodingBridge()], {}, None, []

        monkeypatch.setattr(engine, "_create_bridges", fake_create_bridges_with_bridge)

        result = await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="question",
            mcp_config={"test": {"url": "http://test.invalid"}},
            approve_permissions=False,
            on_event=lambda _event: None,
        )

        assert result == "the answer"

    @pytest.mark.asyncio
    async def test_tool_round_limit_is_not_reported_as_success(self, monkeypatch):
        """A model still requesting tools at the round cap has not completed."""
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        class FakeChatModel:
            def __init__(self):
                self.calls = 0

            def bind_tools(self, _schemas):
                return self

            async def astream(self, _messages):
                self.calls += 1
                yield AIMessage(
                    content=f"Still working in round {self.calls}: ",
                    tool_calls=[{
                        "name": "work",
                        "args": {},
                        "id": f"call-{self.calls}",
                    }],
                )

        class FakeBridge:
            async def call_tool(self, _name, _arguments):
                return "ok"

            async def close(self):
                return None

        chat_model = FakeChatModel()

        async def fake_get_chat_model(*_args, **_kwargs):
            return chat_model

        async def fake_create_bridges(*_args, **_kwargs):
            return (
                [FakeBridge()],
                {"work": FakeBridge()},
                None,
                [{
                    "type": "function",
                    "function": {
                        "name": "work",
                        "description": "Perform work.",
                        "parameters": {"type": "object"},
                    },
                }],
            )

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)
        monkeypatch.setenv("LUCENT_LANGCHAIN_MAX_TOOL_ROUNDS", "3")
        engine = LangChainEngine()
        monkeypatch.setattr(engine, "_create_bridges", fake_create_bridges)

        events = []
        result = await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="keep working",
            mcp_config={"test": {"url": "http://test.invalid"}},
            approve_permissions=False,
            on_event=events.append,
        )

        assert chat_model.calls == 3
        assert result is None
        assert all(event.type != SessionEventType.SESSION_IDLE for event in events)
        assert [event.content for event in events if event.type == SessionEventType.ERROR] == [
            "LangChain tool round limit (3) reached before a final response. The "
            "session was interrupted to stop a repeating tool loop; raise "
            "langchain.max_tool_rounds if this turn legitimately needs more rounds."
        ]

    @pytest.mark.asyncio
    async def test_nonexistent_tool_loop_terminates_at_the_default_round_limit(
        self, monkeypatch
    ):
        """A model stuck on a tool that does not exist is bounded by default.

        Regression for the 2026-12-18 runaway: ``langchain.max_tool_rounds``
        defaulted to 0 == unlimited, so a model that kept requesting a tool
        missing from every surface re-called the provider until the 3600s
        session timeout (1,591 calls in task d0e95804).
        """
        from langchain_core.messages import AIMessage

        from lucent import settings as runtime_settings
        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        monkeypatch.delenv("LUCENT_LANGCHAIN_MAX_TOOL_ROUNDS", raising=False)
        runtime_settings.clear_runtime_setting_cache()
        default_rounds = runtime_settings.langchain_max_tool_rounds()
        assert default_rounds > 0, "the default must bound the loop"

        class FakeChatModel:
            def __init__(self):
                self.calls = 0

            def bind_tools(self, _schemas):
                return self

            async def astream(self, _messages):
                self.calls += 1
                yield AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "tool_that_does_not_exist",
                        "args": {"query": "x"},
                        "id": f"call-{self.calls}",
                    }],
                )

        chat_model = FakeChatModel()

        async def fake_get_chat_model(*_args, **_kwargs):
            return chat_model

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)
        engine = LangChainEngine()

        events = []
        result = await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="do the thing",
            mcp_config=None,
            on_event=events.append,
        )

        # Terminated in a bounded number of provider calls, not by a timeout.
        assert chat_model.calls == default_rounds
        assert result is None
        errors = [e for e in events if e.type == SessionEventType.ERROR]
        assert len(errors) == 1
        assert errors[0].content == (
            f"LangChain tool round limit ({default_rounds}) reached before a final "
            f"response; {default_rounds} of those calls requested a tool that is not "
            "available (last: tool_that_does_not_exist). The session was interrupted "
            "to stop a repeating tool loop; raise langchain.max_tool_rounds if this "
            "turn legitimately needs more rounds."
        )

    @pytest.mark.asyncio
    async def test_unavailable_tool_call_is_emitted_and_turn_continues(self, monkeypatch, caplog):
        """The unavailable-tool branch emits TOOL_CALL/TOOL_RESULT and a warning."""
        import logging

        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        class FakeChatModel:
            def __init__(self):
                self.calls = 0

            def bind_tools(self, _schemas):
                return self

            async def astream(self, _messages):
                self.calls += 1
                if self.calls == 1:
                    yield AIMessage(
                        content="",
                        tool_calls=[{
                            "name": "tool_that_does_not_exist",
                            "args": {},
                            "id": "call-1",
                        }],
                    )
                    return
                yield AIMessage(content="done")

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)
        monkeypatch.setattr(logging.getLogger("lucent"), "propagate", True)
        caplog.set_level(logging.WARNING, logger="lucent.llm.langchain")

        engine = LangChainEngine()
        events = []
        result = await engine.run_session_streaming(
            model="test-model",
            system_message="system",
            prompt="do the thing",
            mcp_config=None,
            on_event=events.append,
        )

        # A single bad request does not fail or truncate the turn.
        assert result == "done"
        assert not [e for e in events if e.type == SessionEventType.ERROR]

        tool_calls = [e for e in events if e.type == SessionEventType.TOOL_CALL]
        tool_results = [e for e in events if e.type == SessionEventType.TOOL_RESULT]
        assert [e.tool_name for e in tool_calls] == ["tool_that_does_not_exist"]
        assert [e.tool_name for e in tool_results] == ["tool_that_does_not_exist"]
        assert tool_results[0].tool_output == (
            "Error calling tool tool_that_does_not_exist: tool is not available"
        )

        warnings = [
            r for r in caplog.records
            if "requested unavailable tool" in r.message
        ]
        assert warnings and "tool_that_does_not_exist" in warnings[0].message

    @pytest.mark.asyncio
    async def test_builtin_tools_are_bound_and_executed(self, tmp_path, monkeypatch):
        """LangChain engine binds built-in tools and runs them with no MCP config."""
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        monkeypatch.setenv("LUCENT_LANGCHAIN_TOOLS_ROOT", str(tmp_path))

        bound_schemas: dict = {}

        class FakeChatModel:
            def __init__(self):
                self._call = 0

            def bind_tools(self, schemas):
                bound_schemas["names"] = {s["function"]["name"] for s in schemas}
                return self

            async def ainvoke(self, messages):
                self._call += 1
                if self._call == 1:
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "create_file",
                                "args": {"path": "out.txt", "content": "hi"},
                                "id": "call_1",
                            }
                        ],
                    )
                return AIMessage(content="done")

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)

        engine = LangChainEngine()
        result = await engine.run_session(
            model="qwen3.6:latest",
            system_message="sys",
            prompt="make a file",
            mcp_config=None,
        )

        assert result == "done"
        # Built-in tools were bound even without any MCP config.
        assert "create_file" in bound_schemas["names"]
        assert "web_fetch" in bound_schemas["names"]
        # The tool actually executed against the confined root.
        assert (tmp_path / "out.txt").read_text() == "hi"

    @pytest.mark.asyncio
    async def test_managed_mcp_proxy_tools_are_bound_by_native_name(self, monkeypatch):
        """Managed MCP proxies must not expose run_managed_tool to the model."""
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine
        from lucent.services.managed_tools import ManagedToolExecutionResult

        bound_names: set[str] = set()
        executor_calls: list[dict] = []

        class FakeChatModel:
            def __init__(self):
                self.call_count = 0

            def bind_tools(self, schemas):
                bound_names.update(schema["function"]["name"] for schema in schemas)
                return self

            async def ainvoke(self, _messages):
                self.call_count += 1
                if self.call_count == 1:
                    return AIMessage(
                        content="",
                        tool_calls=[{
                            "name": "search_repositories",
                            "args": {"query": "lucent"},
                            "id": "call_1",
                        }],
                    )
                return AIMessage(content="done")

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        async def fake_get_pool():
            return object()

        async def fake_execute(self, **kwargs):
            executor_calls.append(kwargs)
            return ManagedToolExecutionResult(ok=True, result={"content": "matched"})

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)
        monkeypatch.setattr("lucent.db.get_pool", fake_get_pool)
        monkeypatch.setattr(
            "lucent.services.managed_tools.ManagedToolExecutor.execute", fake_execute
        )

        result = await LangChainEngine().run_session(
            model="qwen3.6:latest",
            system_message="sys",
            prompt="search GitHub",
            approve_permissions=False,
            audit_context={
                "organization_id": "org-1",
                "user_id": "user-1",
                "agent_definition_id": "agent-1",
            },
            managed_tools=[{
                "id": "proxy-1",
                "name": "github_mcp_proxy",
                "runtime_config": {"mcp_proxy": True},
                "discovered_tools": [{
                    "name": "search_repositories",
                    "description": "Search GitHub repositories.",
                    "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
                }],
            }],
        )

        assert result == "done"
        assert "search_repositories" in bound_names
        assert "run_managed_tool" not in bound_names
        assert executor_calls[0]["arguments"] == {
            "tool": "search_repositories",
            "arguments": {"query": "lucent"},
        }

    @pytest.mark.asyncio
    async def test_failed_mcp_bridge_does_not_abort_session(self, tmp_path, monkeypatch):
        """An SSRF-blocked/unreachable MCP server is skipped, not fatal.

        Built-in tools must still run so the task can complete.
        """
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine, mcp_bridge
        from lucent.llm.langchain_engine import LangChainEngine
        from lucent.url_validation import SSRFError

        monkeypatch.setenv("LUCENT_LANGCHAIN_TOOLS_ROOT", str(tmp_path))

        # Simulate the real failure: bridge construction rejects the URL.
        def boom(*_args, **_kwargs):
            raise SSRFError("blocked address 127.0.0.1")

        monkeypatch.setattr(mcp_bridge, "MCPToolBridge", boom)

        class FakeChatModel:
            def __init__(self):
                self._call = 0

            def bind_tools(self, schemas):
                return self

            async def ainvoke(self, messages):
                self._call += 1
                if self._call == 1:
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "create_file",
                                "args": {"path": "z.txt", "content": "ok"},
                                "id": "c1",
                            }
                        ],
                    )
                return AIMessage(content="done")

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)

        engine = LangChainEngine()
        result = await engine.run_session(
            model="qwen3.6:latest",
            system_message="sys",
            prompt="make a file",
            mcp_config={
                "memory-server": {
                    "type": "http",
                    "url": "http://localhost:8765/mcp",
                    "headers": {},
                    "tools": ["*"],
                }
            },
        )

        assert result == "done"
        # The blocked bridge did not abort the session; built-in tool ran.
        assert (tmp_path / "z.txt").read_text() == "ok"

    @pytest.mark.asyncio
    async def test_internal_mcp_config_bypasses_ssrf_validation(self, monkeypatch):
        """Lucent's own MCP endpoint (internal=True) must skip SSRF validation.

        On a clean install the endpoint defaults to a loopback URL
        (http://localhost:8766/mcp). With no allowlist configured that host
        would be SSRF-blocked, the bridge would be skipped, and tools like
        get_skill_definition would never load — so the model just emits raw
        tool-call JSON. The internal flag is what keeps it working out of the
        box; external (user-supplied) servers must still be validated.
        """
        from lucent.llm.langchain_engine import LangChainEngine

        # Ensure no allowlist is set, mirroring a clean `docker-compose up`.
        monkeypatch.delenv("LUCENT_MCP_URL_ALLOWLIST", raising=False)

        captured: list[tuple[str, bool]] = []

        class FakeBridge:
            def __init__(self, *, mcp_url, skip_url_validation=False, **_kwargs):
                captured.append((mcp_url, skip_url_validation))

            async def discover_tools(self):
                return []

            async def close(self):
                return None

        import lucent.llm.mcp_bridge as mcp_bridge

        monkeypatch.setattr(mcp_bridge, "MCPToolBridge", FakeBridge)

        engine = LangChainEngine()
        await engine._create_bridges(
            {
                "memory-server": {
                    "type": "http",
                    "url": "http://localhost:8766/mcp",
                    "headers": {},
                    "tools": ["*"],
                    "internal": True,
                },
                "external": {
                    "type": "http",
                    "url": "https://example.com/mcp",
                    "headers": {},
                    "tools": ["*"],
                },
            }
        )

        by_url = dict(captured)
        # Internal endpoint skips validation; external one does not.
        assert by_url["http://localhost:8766/mcp"] is True
        assert by_url["https://example.com/mcp"] is False

    @pytest.mark.asyncio
    async def test_builtin_tools_excluded_for_restricted_web_chat(self, monkeypatch):
        """approve_permissions=False (restricted web chat) binds only web tools.

        Filesystem and shell built-ins are excluded, but read-only network
        tools (web_fetch, web_search) are bound so chat models can search.
        """
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        bound: dict = {"names": None}

        class FakeChatModel:
            def bind_tools(self, schemas):
                bound["names"] = {
                    s["function"]["name"] for s in schemas if "function" in s
                }
                return self

            async def ainvoke(self, messages):
                return AIMessage(content="ok")

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)

        engine = LangChainEngine()
        result = await engine.run_session(
            model="qwen3.6:latest",
            system_message="sys",
            prompt="hi",
            mcp_config=None,
            approve_permissions=False,
        )
        assert result == "ok"
        # Only read-only network tools are bound; no filesystem/shell tools.
        assert bound["names"] == {"web_fetch", "web_search"}



class TestModelResolve:
    def test_resolve_anthropic(self):
        from lucent.llm.langchain_engine import _resolve_model

        provider, model_id = _resolve_model("claude-opus-4.6")
        assert provider == "anthropic"
        assert model_id == "claude-opus-4-6-20260301"

    def test_resolve_anthropic_latest_default(self):
        from lucent.llm.langchain_engine import _resolve_model

        provider, model_id = _resolve_model("claude-opus-4.7")
        assert provider == "anthropic"
        assert model_id == "claude-opus-4.7"

    def test_resolve_openai(self):
        from lucent.llm.langchain_engine import _resolve_model

        provider, model_id = _resolve_model("gpt-5.2")
        assert provider == "openai"
        assert model_id == "gpt-5.2"

    def test_resolve_google(self):
        from lucent.llm.langchain_engine import _resolve_model

        provider, model_id = _resolve_model("gemini-3-pro")
        assert provider == "google_genai"
        assert model_id == "gemini-3-pro"

    def test_resolve_unknown_infers_prefix(self):
        from lucent.llm.langchain_engine import _resolve_model

        provider, model_id = _resolve_model("claude-future-5.0")
        assert provider == "anthropic"

    def test_resolve_completely_unknown(self):
        from lucent.llm.langchain_engine import _resolve_model

        provider, model_id = _resolve_model("some-custom-model")
        assert provider == ""
        assert model_id == "some-custom-model"


class TestEngineRoutingByModel:
    def teardown_method(self):
        from lucent.llm.langchain_engine import _runtime_model_registry

        _runtime_model_registry.clear()
        reset_engine()

    def test_explicit_langchain_override_wins(self):
        from lucent.llm.langchain_engine import register_model

        register_model(
            "anthropic-via-langchain",
            "anthropic",
            "claude-sonnet-4-6-20260115",
            "langchain",
        )
        engine = get_engine_for_model("anthropic-via-langchain")
        assert engine.name == "langchain"

    def test_explicit_copilot_override_wins(self):
        from lucent.llm.langchain_engine import register_model

        register_model("ollama-via-copilot", "ollama", "llama3.2", "copilot")
        engine = get_engine_for_model("ollama-via-copilot")
        assert engine.name == "copilot"

    def test_auto_override_falls_back_to_provider(self):
        from lucent.llm.langchain_engine import register_model

        register_model("ollama-auto-routing", "ollama", "llama3.2", "auto")
        engine = get_engine_for_model("ollama-auto-routing")
        assert engine.name == "langchain"

    def test_null_engine_preserves_auto_detection(self):
        from lucent.llm.langchain_engine import register_model

        with patch.dict(os.environ, {"LUCENT_LLM_ENGINE": "copilot"}):
            register_model("openai-auto-routing", "openai", "gpt-5.2", None)
            engine = get_engine_for_model("openai-auto-routing")
            assert engine.name == "copilot"

    def test_copilot_override_openai_uses_copilot_sdk(self):
        from lucent.llm.langchain_engine import register_model

        register_model("openai-via-copilot", "openai", "gpt-5.2", "copilot")
        engine = get_engine_for_model("openai-via-copilot")
        assert engine.name == "copilot"

    def test_static_engine_override_for_copilot_hosted_model(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo

        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.setitem(
            model_registry._MODEL_BY_ID,
            "copilot-static-test",
            ModelInfo(
                id="copilot-static-test",
                provider="copilot",
                name="Copilot Static Test",
                category="general",
                api_model_id="copilot-static-test",
                engine="copilot",
            ),
        )
        with patch.dict(os.environ, {"LUCENT_LLM_ENGINE": "langchain"}):
            reset_engine()
            engine = get_engine_for_model("copilot-static-test")
            assert engine.name == "copilot"

    def test_register_model_override_replaces_auto_detection(self):
        from lucent.llm.langchain_engine import register_model

        register_model("switching-model", "ollama", "llama3.2", None)
        assert get_engine_for_model("switching-model").name == "langchain"
        register_model("switching-model", "ollama", "llama3.2", "copilot")
        assert get_engine_for_model("switching-model").name == "copilot"

    def test_registry_update_during_runtime_is_stable(self):
        from lucent.llm.langchain_engine import register_model

        register_model("runtime-race-model", "ollama", "llama3.2", None)
        first_engine = get_engine_for_model("runtime-race-model")
        register_model("runtime-race-model", "ollama", "llama3.2", "copilot")
        second_engine = get_engine_for_model("runtime-race-model")
        assert first_engine.name == "langchain"
        assert second_engine.name == "copilot"

    def test_restart_resync_reloads_engine_preferences(self):
        from lucent.llm.langchain_engine import _runtime_model_registry, register_model

        register_model("restart-sync-model", "anthropic", "claude-sonnet-4-6-20260115", "langchain")
        _runtime_model_registry.clear()  # simulate daemon restart
        register_model("restart-sync-model", "anthropic", "claude-sonnet-4-6-20260115", "langchain")
        engine = get_engine_for_model("restart-sync-model")
        assert engine.name == "langchain"


class TestModelEngineValidation:
    def test_invalid_engine_rejected(self):
        from lucent.llm.model_engine_validation import normalize_engine

        with pytest.raises(ValueError, match="Invalid engine value"):
            normalize_engine("bad-engine")

    def test_unsupported_provider_rejected(self):
        from lucent.llm.model_engine_validation import validate_engine_override

        with pytest.raises(ValueError, match="No engine supports provider"):
            validate_engine_override("mistral", "copilot")

    def test_incompatible_engine_rejected(self):
        from lucent.llm.model_engine_validation import validate_engine_override

        with pytest.raises(ValueError, match="cannot run provider"):
            validate_engine_override("google", "claude_code")

    def test_langchain_missing_provider_package_errors(self, monkeypatch):
        from lucent.llm import model_engine_validation as mev

        def _fake_find_spec(name: str):
            if name == "langchain":
                return object()
            if name == "langchain_anthropic":
                return None
            return object()

        monkeypatch.setattr(mev, "find_spec", _fake_find_spec)
        with pytest.raises(ValueError, match="requires package 'langchain_anthropic'"):
            mev.validate_engine_override("anthropic", "langchain")


class TestModelRegistry:
    def setup_method(self):
        from lucent import model_registry

        model_registry._db_models = None
        model_registry._db_model_by_id = {}
        model_registry._db_enabled_ids = set()
        model_registry._MODEL_BY_ID = {m.id: m for m in model_registry.MODELS}

    def test_api_model_id(self):
        from lucent.model_registry import get_api_model_id

        assert get_api_model_id("claude-opus-4.6") == "claude-opus-4-6-20260301"
        assert get_api_model_id("claude-opus-4.7") == "claude-opus-4.7"
        assert get_api_model_id("gpt-5.2") == "gpt-5.2"
        assert get_api_model_id("unknown-model") == "unknown-model"

    def test_get_provider(self):
        from lucent.model_registry import get_provider

        assert get_provider("claude-opus-4.6") == "anthropic"
        assert get_provider("claude-opus-4.7") == "anthropic"
        assert get_provider("gpt-5.2") == "openai"
        assert get_provider("gemini-3-pro") == "google"
        assert get_provider("unknown") is None

    def test_provider_inference(self):
        from lucent.model_registry import get_provider

        assert get_provider("claude-future") == "anthropic"
        assert get_provider("gpt-6") == "openai"
        assert get_provider("gemini-4") == "google"

    def test_default_model_prefers_enabled_general_model(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, get_default_model_id

        models = [
            ModelInfo(id="expensive-reasoner", provider="x", name="Reasoner", category="reasoning"),
            ModelInfo(id="balanced-default", provider="x", name="Balanced", category="general"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        assert get_default_model_id() == "balanced-default"

    def test_default_model_raises_when_no_models_enabled(self, monkeypatch):
        import pytest

        from lucent import model_registry
        from lucent.model_registry import (
            ModelInfo,
            NoModelsAvailableError,
            get_default_model_id,
        )

        # DB models loaded, but every row is disabled (none in the enabled set).
        models = [
            ModelInfo(id="seed-disabled", provider="x", name="Seed", category="general"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", set())
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        with pytest.raises(NoModelsAvailableError):
            get_default_model_id()

    def test_task_selection_uses_default_without_clear_specialized_need(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(id="balanced-default", provider="x", name="Balanced", category="general"),
            ModelInfo(id="expensive-reasoner", provider="x", name="Reasoner", category="reasoning"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(agent_type="planning", title="Break down request")

        assert selection.model_id == "balanced-default"
        assert selection.source == "default"

    def test_task_selection_specializes_for_clear_reasoning_signal(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(id="balanced-default", provider="x", name="Balanced", category="general"),
            ModelInfo(id="deep-reasoner", provider="x", name="Deep", category="reasoning"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(
            agent_type="research",
            title="Investigate root cause of a complex architecture issue",
        )

        assert selection.model_id == "deep-reasoner"
        assert selection.source == "specialized"

    def test_planning_selection_can_override_fast_default_for_complex_work(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(id="deep-reasoner", provider="x", name="Deep", category="reasoning"),
            ModelInfo(id="cheap-fast", provider="x", name="Cheap", category="fast"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(
            agent_type="planning",
            title="Build proof-of-concept business planning repo",
            description="Create a multi-step strategy, synthesis, roadmap, and risk plan.",
            require_tools=True,
        )

        assert selection.default_model_id == "cheap-fast"
        assert selection.model_id == "deep-reasoner"
        assert selection.requested_category == "reasoning"
        assert selection.source == "specialized"

    def test_task_selection_uses_fast_for_memory_when_available(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(id="balanced-default", provider="x", name="Balanced", category="general"),
            ModelInfo(id="cheap-fast", provider="x", name="Cheap", category="fast"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(agent_type="memory", title="Tag memories")

        assert selection.model_id == "cheap-fast"
        assert selection.source == "specialized"

    def test_task_selection_filters_non_tool_models_when_required(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(
                id="cheap-fast-no-tools",
                provider="ollama",
                name="Cheap",
                category="fast",
                supports_tools=False,
            ),
            ModelInfo(id="tool-default", provider="x", name="Tool", category="general"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(
            agent_type="memory",
            title="Tag memories",
            require_tools=True,
        )

        assert selection.model_id == "tool-default"

    def test_task_selection_does_not_honor_explicit_non_tool_model_for_tool_task(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(
                id="local-text-only",
                provider="ollama",
                name="Text Only",
                category="fast",
                supports_tools=False,
            ),
            ModelInfo(id="tool-default", provider="x", name="Tool", category="general"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(
            agent_type="memory",
            title="Tag memories",
            explicit_model="local-text-only",
            require_tools=True,
        )

        assert selection.model_id == "tool-default"
        assert "lacks required capability" in selection.reason

    def test_high_risk_memory_task_prefers_reasoning_over_fast(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, select_model_for_task

        models = [
            ModelInfo(id="balanced-default", provider="x", name="Balanced", category="general"),
            ModelInfo(id="cheap-fast", provider="x", name="Cheap", category="fast"),
            ModelInfo(id="deep-reasoner", provider="x", name="Deep", category="reasoning"),
        ]
        monkeypatch.setattr(model_registry, "_db_models", models)
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id for m in models})
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in models})

        selection = select_model_for_task(
            agent_type="memory",
            title="Soft-delete retired memories and verify zero active records",
            require_tools=True,
        )

        assert selection.model_id == "deep-reasoner"
        assert selection.requested_category == "reasoning"

    def test_validate_model_can_require_tools(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, validate_model

        m = ModelInfo(
            id="text-only",
            provider="ollama",
            name="Text Only",
            category="general",
            supports_tools=False,
        )
        monkeypatch.setattr(model_registry, "_db_models", [m])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {m.id: m})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {m.id})

        assert validate_model("text-only") is None
        error = validate_model("text-only", require_tools=True)
        assert error is not None
        assert "does not support tool" in error

    @pytest.mark.asyncio
    async def test_db_load_keeps_null_engine_for_existing_models(self, monkeypatch):
        from lucent import model_registry

        class _Repo:
            def __init__(self, _pool):
                pass

            async def list_models(self, **_kwargs):
                return {
                    "items": [
                        {
                            "id": "legacy-null-engine-model",
                            "provider": "openai",
                            "name": "Legacy",
                            "category": "general",
                            "api_model_id": "gpt-4.1",
                            "engine": None,
                            "is_enabled": True,
                        }
                    ]
                }

        monkeypatch.setattr("lucent.db.models.ModelRepository", _Repo)
        loaded = await model_registry.load_models_from_db(object())
        match = next(m for m in loaded if m.id == "legacy-null-engine-model")
        assert match.engine is None

    @pytest.mark.asyncio
    async def test_db_reload_resyncs_engine_preferences(self, monkeypatch):
        from lucent import model_registry

        class _Repo:
            def __init__(self, _pool):
                pass

            async def list_models(self, **_kwargs):
                return {
                    "items": [
                        {
                            "id": "resync-model",
                            "provider": "anthropic",
                            "name": "Resync",
                            "category": "general",
                            "api_model_id": "claude-sonnet-4-6-20260115",
                            "engine": "langchain",
                            "is_enabled": True,
                        }
                    ]
                }

        monkeypatch.setattr("lucent.db.models.ModelRepository", _Repo)
        loaded = await model_registry.load_models_from_db(object())
        match = next(m for m in loaded if m.id == "resync-model")
        assert match.engine == "langchain"

    @pytest.mark.asyncio
    async def test_db_load_registers_ollama_model_for_runtime_routing(self, monkeypatch):
        from lucent import model_registry
        from lucent.llm.langchain_engine import _resolve_model, _runtime_model_registry

        class _Repo:
            def __init__(self, _pool):
                pass

            async def list_models(self, **_kwargs):
                return {
                    "items": [
                        {
                            "id": "local-llama",
                            "provider": "ollama",
                            "name": "Local Llama",
                            "category": "general",
                            "api_model_id": "llama3.2:latest",
                            "engine": None,
                            "is_enabled": True,
                        }
                    ]
                }

        _runtime_model_registry.clear()
        monkeypatch.setattr("lucent.db.models.ModelRepository", _Repo)
        try:
            await model_registry.load_models_from_db(object())
            provider, provider_model_id = _resolve_model("local-llama")
            assert provider == "ollama"
            assert provider_model_id == "llama3.2:latest"
            assert get_engine_for_model("local-llama").name == "langchain"
        finally:
            _runtime_model_registry.clear()
            monkeypatch.setattr(model_registry, "_db_models", None)
            monkeypatch.setattr(
                model_registry,
                "_MODEL_BY_ID",
                {m.id: m for m in model_registry.MODELS},
            )


class TestValidateModel:
    """Tests for validate_model — strict/lenient modes, known/unknown/disabled models."""

    def test_known_hardcoded_model_accepted(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import MODELS, validate_model

        # Reset to hardcoded models (prior tests may have called load_models_from_db)
        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in MODELS})
        assert validate_model("claude-sonnet-4.6") is None

    def test_unknown_model_rejected_strict(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import validate_model

        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.delenv("LUCENT_MODEL_VALIDATION", raising=False)
        result = validate_model("totally-fake-model-xyz")
        assert result is not None
        assert "Unknown model" in result
        assert "totally-fake-model-xyz" in result
        assert "list_available_models" in result

    def test_unknown_model_accepted_lenient(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import validate_model

        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.setenv("LUCENT_MODEL_VALIDATION", "lenient")
        assert validate_model("totally-fake-model-xyz") is None

    def test_disabled_db_model_rejected(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, validate_model

        disabled = ModelInfo(id="off-model", provider="openai", name="Off", category="general")
        monkeypatch.setattr(model_registry, "_db_models", [disabled])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {"off-model": disabled})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", set())
        result = validate_model("off-model")
        assert result is not None
        assert "disabled" in result.lower()

    def test_enabled_db_model_accepted(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, validate_model

        m = ModelInfo(id="on-model", provider="openai", name="On", category="general")
        monkeypatch.setattr(model_registry, "_db_models", [m])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {"on-model": m})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {"on-model"})
        assert validate_model("on-model") is None

    def test_unknown_db_model_rejected_strict(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, validate_model

        m = ModelInfo(id="real-model", provider="openai", name="Real", category="general")
        monkeypatch.setattr(model_registry, "_db_models", [m])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {"real-model": m})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {"real-model"})
        monkeypatch.delenv("LUCENT_MODEL_VALIDATION", raising=False)
        result = validate_model("not-in-db")
        assert result is not None
        assert "Unknown model" in result
        assert "real-model" in result  # listed in available models

    def test_unknown_db_model_accepted_lenient(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import ModelInfo, validate_model

        m = ModelInfo(id="real-model", provider="openai", name="Real", category="general")
        monkeypatch.setattr(model_registry, "_db_models", [m])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {"real-model": m})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {"real-model"})
        monkeypatch.setenv("LUCENT_MODEL_VALIDATION", "lenient")
        assert validate_model("not-in-db") is None

    def test_strict_is_default(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import validate_model

        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.delenv("LUCENT_MODEL_VALIDATION", raising=False)
        assert validate_model("nonexistent-model") is not None

    def test_error_message_lists_available_models(self, monkeypatch):
        from lucent import model_registry
        from lucent.model_registry import MODELS, validate_model

        monkeypatch.setattr(model_registry, "_db_models", None)
        monkeypatch.setattr(model_registry, "_MODEL_BY_ID", {m.id: m for m in MODELS})
        monkeypatch.delenv("LUCENT_MODEL_VALIDATION", raising=False)
        result = validate_model("bad-model")
        assert "claude-sonnet-4.6" in result  # hardcoded model appears in list


class TestClaudeCodeTurnCap:
    """A session must be bounded in TURNS, not only wall-clock.

    An engine session whose model keeps replying without ever emitting a tool
    call runs until the timeout. One verification task produced ~15 turns/minute
    for 26 minutes (several hundred turns, zero tool calls) because no cap
    existed — a wall clock at ~4s/turn is a poor bound on that failure mode.
    """

    def test_default_cap_is_set_and_finite(self):
        from lucent.llm.claude_code_engine import DEFAULT_MAX_TURNS

        assert DEFAULT_MAX_TURNS > 0

    def test_context_override_wins(self):
        from lucent.llm.claude_code_engine import _resolve_max_turns

        assert _resolve_max_turns({"max_turns": 7}) == 7

    def test_zero_disables_the_cap(self):
        from lucent.llm.claude_code_engine import _resolve_max_turns

        assert _resolve_max_turns({"max_turns": 0}) is None
        assert _resolve_max_turns({"max_turns": -5}) is None

    def test_default_applies_without_an_override(self):
        from lucent.llm.claude_code_engine import DEFAULT_MAX_TURNS, _resolve_max_turns

        assert _resolve_max_turns(None) == DEFAULT_MAX_TURNS
        assert _resolve_max_turns({}) == DEFAULT_MAX_TURNS
        # A malformed override must not disable the guard.
        assert _resolve_max_turns({"max_turns": "nonsense"}) == DEFAULT_MAX_TURNS

    def test_options_carry_the_cap(self):
        """The cap must reach ClaudeAgentOptions, not just be computed."""
        from lucent.llm.claude_code_engine import ClaudeCodeEngine

        engine = ClaudeCodeEngine()
        if not engine or not hasattr(engine, "_build_options"):
            pytest.skip("engine unavailable")
        try:
            options = engine._build_options(
                model="claude-sonnet-4.5",
                system_message="sys",
                mcp_config=None,
                reasoning_effort=None,
                approve_permissions=True,
                provider_session_id=None,
                resume=False,
                audit_context={"max_turns": 9},
                include_partial=False,
                native_env={},
                approval=None,
            )
        except RuntimeError:
            pytest.skip("claude-agent-sdk not installed")
        assert options.max_turns == 9


class TestOllamaPromptCacheTelemetry:
    """Ollama prompt-cache reuse must reach the usage ledger.

    Ollama reports ``prompt_eval_cached_count`` alongside ``prompt_eval_count``,
    but its Python client models only the latter and drops the rest, and
    ``langchain_ollama`` builds ``usage_metadata`` from totals alone. Before this
    was wired up every Ollama call was ledgered as fully uncached — the Usage
    report's cache columns stayed at zero and uncached input was overstated by
    the whole cached prefix.
    """

    def test_attaches_ollama_cached_count_to_normalized_usage(self):
        from lucent.llm.token_usage import normalize_token_usage, with_prompt_cache_read

        usage = normalize_token_usage({"input_tokens": 741, "output_tokens": 4})
        assert usage["cache_read_tokens"] == 0

        merged = with_prompt_cache_read(
            usage, {"prompt_eval_count": 741, "prompt_eval_cached_count": 736}
        )
        assert merged["cache_read_tokens"] == 736

    def test_never_overrides_a_provider_reported_cache_read(self):
        from lucent.llm.token_usage import normalize_token_usage, with_prompt_cache_read

        usage = normalize_token_usage(
            {"input_tokens": 100, "output_tokens": 5, "input_token_details": {"cache_read": 40}}
        )
        merged = with_prompt_cache_read(usage, {"prompt_eval_cached_count": 90})
        assert merged["cache_read_tokens"] == 40

    def test_clamps_cache_read_to_the_prompt_size(self):
        """``input - cache_read`` derives uncached input for quotas and reports."""
        from lucent.llm.token_usage import normalize_token_usage, with_prompt_cache_read

        usage = normalize_token_usage({"input_tokens": 10, "output_tokens": 1})
        merged = with_prompt_cache_read(usage, {"prompt_eval_cached_count": 99})
        assert merged["cache_read_tokens"] == 10

    def test_leaves_usage_untouched_without_ollama_metrics(self):
        from lucent.llm.token_usage import normalize_token_usage, with_prompt_cache_read

        usage = normalize_token_usage({"input_tokens": 10, "output_tokens": 1})
        assert with_prompt_cache_read(usage, None)["cache_read_tokens"] == 0
        assert with_prompt_cache_read(usage, {"model": "x"})["cache_read_tokens"] == 0

    def test_reopened_response_models_retain_undeclared_metrics(self):
        from lucent.llm.langchain_engine import _retain_ollama_server_metrics

        pytest.importorskip("ollama")
        _retain_ollama_server_metrics()
        from ollama._types import ChatResponse

        raw = {
            "model": "m",
            "created_at": "2026-12-11T00:57:51Z",
            "done": True,
            "prompt_eval_count": 16,
            "prompt_eval_cached_count": 12,
            "eval_count": 8,
            "message": {"role": "assistant", "content": "hi"},
        }
        response = ChatResponse.model_validate(raw)
        assert response.get("prompt_eval_cached_count") == 12

    def test_engine_reports_ollama_cache_read_in_its_usage_event(self, monkeypatch):
        from langchain_core.messages import AIMessage

        from lucent.llm import langchain_engine
        from lucent.llm.langchain_engine import LangChainEngine

        class FakeChatModel:
            def bind_tools(self, _schemas):
                return self

            async def astream(self, _messages):
                yield AIMessage(
                    content="the answer",
                    usage_metadata={
                        "input_tokens": 741,
                        "output_tokens": 4,
                        "total_tokens": 745,
                    },
                    response_metadata={
                        "prompt_eval_count": 741,
                        "prompt_eval_cached_count": 736,
                    },
                )

        async def fake_get_chat_model(*_args, **_kwargs):
            return FakeChatModel()

        monkeypatch.setattr(langchain_engine, "_get_chat_model", fake_get_chat_model)
        events: list = []
        engine = LangChainEngine()

        asyncio.run(
            engine.run_session_streaming(
                model="local-model",
                system_message="system",
                prompt="question",
                approve_permissions=False,
                on_event=events.append,
            )
        )

        usage = next(
            e.usage
            for e in events
            if e.type == SessionEventType.USAGE and e.usage is not None
        )
        assert usage["input_tokens"] == 741
        assert usage["cache_read_tokens"] == 736
