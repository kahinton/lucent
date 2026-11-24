"""Tests for the MCP server entry point (src/lucent/server.py).

Tests server configuration, tool registration, prompt registration,
ASGI app creation, and auth middleware behavior.
"""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from mcp.server import MCPServer as FastMCP
from mcp.server.context import ServerRequestContext
from mcp.types import CallToolResult, TextContent

# ============================================================================
# Server Configuration
# ============================================================================


class TestServerConfig:
    """Tests for server configuration defaults and env overrides."""

    def test_default_host(self):
        """Test that default host is 0.0.0.0."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LUCENT_HOST", None)
            # Re-import to pick up env
            import importlib

            import lucent.server as srv

            importlib.reload(srv)
            assert srv.HOST == "0.0.0.0"

    def test_default_port(self):
        """Test that default port is 8766."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LUCENT_PORT", None)
            import importlib

            import lucent.server as srv

            importlib.reload(srv)
            assert srv.PORT == 8766

    def test_custom_host(self):
        """Test that LUCENT_HOST env var overrides default."""
        with patch.dict(os.environ, {"LUCENT_HOST": "127.0.0.1"}):
            import importlib

            import lucent.server as srv

            importlib.reload(srv)
            assert srv.HOST == "127.0.0.1"

    def test_custom_port(self):
        """Test that LUCENT_PORT env var overrides default."""
        with patch.dict(os.environ, {"LUCENT_PORT": "9999"}):
            import importlib

            import lucent.server as srv

            importlib.reload(srv)
            assert srv.PORT == 9999


# ============================================================================
# MCP Transport Security (DNS-rebinding allowlist)
# ============================================================================


def _validate_host(settings, host: str) -> bool:
    """Mirror the MCP SDK's TransportSecurityMiddleware host check."""
    if host in settings.allowed_hosts:
        return True
    for allowed in settings.allowed_hosts:
        if allowed.endswith(":*") and host.startswith(allowed[:-2] + ":"):
            return True
    return False


class TestMcpTransportSecurity:
    """Regression tests for the MCP DNS-rebinding allowlist.

    MCP SDK >=1.27 auto-enables DNS-rebinding protection and, by default, only
    permits loopback Host headers. Lucent clients (the daemon) reach the server
    by service name (e.g. http://lucent:8766/mcp), which the default allowlist
    rejects with HTTP 421. These tests pin the configurable allowlist behavior.
    """

    def _build(self, env: dict[str, str]):
        import importlib

        with patch.dict(os.environ, env, clear=False):
            for key in ("LUCENT_MCP_ALLOWED_HOSTS", "LUCENT_MCP_URL", "LUCENT_PUBLIC_URL"):
                if key not in env:
                    os.environ.pop(key, None)
            import lucent.server as srv

            importlib.reload(srv)
            return srv._build_mcp_transport_security()

    def test_loopback_always_allowed(self):
        settings = self._build({})
        assert settings.enable_dns_rebinding_protection is True
        assert _validate_host(settings, "localhost:8766")
        assert _validate_host(settings, "127.0.0.1:8766")

    def test_service_name_allowed_via_env(self):
        settings = self._build({"LUCENT_MCP_ALLOWED_HOSTS": "lucent"})
        # The daemon's in-network host must be accepted (was 421 before the fix).
        assert _validate_host(settings, "lucent:8766")
        assert _validate_host(settings, "lucent")

    def test_host_derived_from_mcp_url(self):
        settings = self._build({"LUCENT_MCP_URL": "http://lucent:8766/mcp"})
        assert _validate_host(settings, "lucent:8766")

    def test_unknown_host_rejected(self):
        settings = self._build({"LUCENT_MCP_ALLOWED_HOSTS": "lucent"})
        assert not _validate_host(settings, "evil.example:8766")


# ============================================================================
# Tool Registration
# ============================================================================


class TestToolRegistration:
    """Tests that register_tools registers all expected MCP tools."""

    def test_register_tools_adds_expected_tools(self):
        """Test that register_tools registers the core tool set."""
        from lucent.tools.memories import register_tools

        mcp = FastMCP("test-registration")
        register_tools(mcp)

        tool_names = set(mcp._tool_manager._tools.keys())

        expected_tools = {
            "create_memory",
            "get_memory",
            "get_memories",
            "get_current_user_context",
            "search_memories",
            "search_memories_full",
            "update_memory",
            "delete_memory",
            "get_existing_tags",
            "get_tag_suggestions",
            "get_memory_versions",
            "restore_memory_version",
            "create_daemon_task",
            "claim_task",
            "release_claim",
            "export_memories",
            "import_memories",
        }

        for tool in expected_tools:
            assert tool in tool_names, f"Missing expected tool: {tool}"

    def test_register_tools_idempotent(self):
        """Test that calling register_tools twice doesn't break things."""
        from lucent.tools.memories import register_tools

        mcp = FastMCP("test-idempotent")
        register_tools(mcp)
        count_first = len(mcp._tool_manager._tools)
        register_tools(mcp)
        count_second = len(mcp._tool_manager._tools)

        # FastMCP overwrites tools with the same name, so count should stay same
        assert count_second >= count_first


# ============================================================================
# Prompt Registration
# ============================================================================


class TestPromptRegistration:
    """Tests for server-level prompt registration."""

    def test_memory_usage_guide_returns_string(self):
        """Test that the memory_usage_guide prompt returns content."""
        from lucent.server import memory_usage_guide

        result = memory_usage_guide()
        assert isinstance(result, str)
        assert len(result) > 100  # Should be substantial
        assert "memory" in result.lower()

    def test_memory_usage_guide_short_returns_string(self):
        """Test that the short guide returns shorter content."""
        from lucent.server import memory_usage_guide, memory_usage_guide_short

        short = memory_usage_guide_short()
        full = memory_usage_guide()
        assert isinstance(short, str)
        assert len(short) > 50
        assert len(short) <= len(full)

    def test_user_introduction_returns_string(self):
        """Test that the user_introduction prompt returns content."""
        from lucent.server import user_introduction

        result = user_introduction()
        assert isinstance(result, str)
        assert len(result) > 50


# ============================================================================
# get_mcp_app
# ============================================================================


class TestGetMcpApp:
    """Tests for the get_mcp_app function."""

    def test_returns_asgi_app(self):
        """Test that get_mcp_app returns a valid ASGI-like app."""
        from lucent.server import get_mcp_app

        app = get_mcp_app()
        assert app is not None
        # Starlette app should have routes
        assert hasattr(app, "routes")


# ============================================================================
# MCPAuthMiddleware
# ============================================================================


class TestMCPAuthMiddleware:
    """Tests for the MCPAuthMiddleware ASGI middleware."""

    def _make_scope(self, path="/mcp", headers=None):
        """Build a minimal ASGI HTTP scope."""
        raw_headers = []
        if headers:
            for k, v in headers.items():
                raw_headers.append((k.encode(), v.encode()))
        return {
            "type": "http",
            "path": path,
            "headers": raw_headers,
        }

    @pytest.fixture
    def inner_app(self):
        """A simple inner ASGI app that records whether it was called."""
        calls = []

        async def app(scope, receive, send):
            calls.append(scope)

        app._calls = calls
        return app

    async def test_non_http_passes_through(self, inner_app):
        """Test that non-HTTP scopes (e.g., websocket) pass through."""
        from lucent.server import MCPAuthMiddleware

        middleware = MCPAuthMiddleware(inner_app)
        scope = {"type": "websocket", "path": "/mcp"}
        await middleware(scope, AsyncMock(), AsyncMock())

        assert len(inner_app._calls) == 1

    async def test_non_mcp_path_passes_through(self, inner_app):
        """Test that non-/mcp paths pass through without auth."""
        from lucent.server import MCPAuthMiddleware

        middleware = MCPAuthMiddleware(inner_app)
        scope = self._make_scope(path="/api/health")
        await middleware(scope, AsyncMock(), AsyncMock())

        assert len(inner_app._calls) == 1

    async def test_mcp_no_auth_header_returns_401(self):
        """Test that /mcp requests without auth header get 401."""
        from lucent.server import MCPAuthMiddleware

        inner = AsyncMock()
        middleware = MCPAuthMiddleware(inner)
        scope = self._make_scope(path="/mcp")

        responses = []

        async def mock_send(message):
            responses.append(message)

        await middleware(scope, AsyncMock(), mock_send)

        # Inner app should NOT have been called
        inner.assert_not_awaited()
        # Should have sent a response
        assert len(responses) >= 1
        # First message should be http.response.start with 401
        start_msg = responses[0]
        assert start_msg["type"] == "http.response.start"
        assert start_msg["status"] == 401

    async def test_mcp_invalid_api_key_returns_401(self):
        """Test that /mcp with a non-hs_ prefixed key gets 401."""
        from lucent.server import MCPAuthMiddleware

        inner = AsyncMock()
        middleware = MCPAuthMiddleware(inner)
        scope = self._make_scope(
            path="/mcp",
            headers={"authorization": "Bearer invalid_key_here"},
        )

        responses = []

        async def mock_send(message):
            responses.append(message)

        await middleware(scope, AsyncMock(), mock_send)

        inner.assert_not_awaited()
        start_msg = responses[0]
        assert start_msg["status"] == 401

    async def test_mcp_path_prefix_matches(self):
        """Test that paths like /mcp/messages also trigger auth."""
        from lucent.server import MCPAuthMiddleware

        inner = AsyncMock()
        middleware = MCPAuthMiddleware(inner)
        scope = self._make_scope(path="/mcp/messages")

        responses = []

        async def mock_send(message):
            responses.append(message)

        await middleware(scope, AsyncMock(), mock_send)

        # Should still get 401 (no auth header)
        inner.assert_not_awaited()
        assert responses[0]["status"] == 401

    async def test_mcp_api_key_rejects_suspended_organization(
        self, inner_app, db_pool, test_user
    ):
        """MCP API-key auth enforces the same suspension gate as REST auth."""
        from lucent.db import ApiKeyRepository, OrganizationRepository
        from lucent.server import MCPAuthMiddleware

        _, plain_key = await ApiKeyRepository(db_pool).create(
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
            name="Suspended MCP Key",
        )
        org_repo = OrganizationRepository(db_pool)
        await org_repo.set_suspended(test_user["organization_id"], suspended=True)
        responses = []

        async def mock_send(message):
            responses.append(message)

        try:
            await MCPAuthMiddleware(inner_app)(
                self._make_scope(
                    headers={"authorization": f"Bearer {plain_key}"}
                ),
                AsyncMock(),
                mock_send,
            )
        finally:
            await org_repo.set_suspended(test_user["organization_id"], suspended=False)

        assert inner_app._calls == []
        assert responses[0]["status"] == 401

    async def test_mcp_rejects_admin_orgs_scoped_key(
        self, inner_app, db_pool, test_user
    ):
        """A control-plane key must not reach the tenant data plane via MCP.

        MCP has its own auth path; without this gate the key would act as its
        hyperadmin owner inside the data plane, bypassing the REST allowlist.
        """
        from lucent.db import ApiKeyRepository
        from lucent.db.api_key import ADMIN_ORGS_SCOPE
        from lucent.server import MCPAuthMiddleware

        _, plain_key = await ApiKeyRepository(db_pool).create(
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
            name="Control-plane MCP Key",
            scopes=[ADMIN_ORGS_SCOPE],
        )
        responses = []

        async def mock_send(message):
            responses.append(message)

        await MCPAuthMiddleware(inner_app)(
            self._make_scope(
                path="/mcp",
                headers={"authorization": f"Bearer {plain_key}"},
            ),
            AsyncMock(),
            mock_send,
        )

        assert inner_app._calls == []
        assert responses[0]["status"] == 403


class TestMCPAuthScopePolicy:
    """`/mcp` accepts a key only when none of its scopes are REST-only.

    These are unit tests: the API-key repository, user lookup, org gate, and
    rate limiter are stubbed, so the middleware's scope policy is proven in
    isolation from REST and without the test database.
    """

    def _make_scope(self, path="/mcp", headers=None):
        raw_headers = []
        if headers:
            for k, v in headers.items():
                raw_headers.append((k.encode(), v.encode()))
        return {"type": "http", "path": path, "headers": raw_headers}

    @pytest.fixture
    def inner_app(self):
        """Inner app that records whether the request reached it."""
        calls = []

        async def app(scope, receive, send):
            calls.append(scope)

        app._calls = calls
        return app

    async def _invoke(self, inner_app, scopes):
        """Run the middleware with a verified key carrying ``scopes``."""
        key_info = {
            "id": uuid4(),
            "user_id": uuid4(),
            "scopes": scopes,
            "memory_scope": None,
            "memory_scope_user_id": None,
        }
        user = {
            "id": key_info["user_id"],
            "organization_id": uuid4(),
            "role": "member",
        }
        api_key_repo = MagicMock()
        api_key_repo.verify = AsyncMock(return_value=key_info)
        user_repo = MagicMock()
        user_repo.get_by_id = AsyncMock(return_value=user)
        limiter = MagicMock()
        limiter.check_rate_limit.return_value = SimpleNamespace(
            allowed=True, headers={}
        )

        responses = []

        async def send(message):
            responses.append(message)

        with (
            patch("lucent.db.get_pool", AsyncMock(return_value=object())),
            patch("lucent.db.ApiKeyRepository", return_value=api_key_repo),
            patch("lucent.db.UserRepository", return_value=user_repo),
            patch(
                "lucent.server.organization_allows_access",
                AsyncMock(return_value=True),
            ),
            patch("lucent.server.get_rate_limiter", return_value=limiter),
        ):
            from lucent.server import MCPAuthMiddleware

            await MCPAuthMiddleware(inner_app)(
                self._make_scope(headers={"authorization": "Bearer hs_test_key"}),
                AsyncMock(),
                send,
            )

        return responses

    async def test_sandbox_bridge_key_refused_naming_the_scope(self, inner_app):
        """The REST-only sandbox bridge key must never reach MCP."""
        responses = await self._invoke(
            inner_app, ["sandbox-memory", "sandbox-task-events"]
        )

        assert inner_app._calls == []
        assert responses[0]["status"] == 403
        body = responses[1]["body"]
        assert b"sandbox-memory" in body, body
        assert b"REST-only" in body, body

    async def test_sandbox_scope_mixed_with_other_scopes_is_refused(self, inner_app):
        """A key carrying a REST-only scope is refused even with other scopes."""
        responses = await self._invoke(
            inner_app, ["remote-session", "sandbox-memory"]
        )

        assert inner_app._calls == []
        assert responses[0]["status"] == 403
        assert b"sandbox-memory" in responses[1]["body"]

    async def test_remote_session_key_still_reaches_mcp(self, inner_app):
        """Remote engine session keys authenticate /mcp — that is their job."""
        responses = await self._invoke(inner_app, ["remote-session"])

        assert len(inner_app._calls) == 1
        assert responses == []

    async def test_plain_user_key_still_reaches_mcp(self, inner_app):
        """A default user key (read/write) is not a REST-only credential."""
        responses = await self._invoke(inner_app, ["read", "write"])

        assert len(inner_app._calls) == 1
        assert responses == []

    async def test_key_with_no_scopes_still_reaches_mcp(self, inner_app):
        """A key with an empty scope list is a plain user key; it stays valid."""
        responses = await self._invoke(inner_app, [])

        assert len(inner_app._calls) == 1
        assert responses == []

    async def test_admin_orgs_key_is_still_refused(self, inner_app):
        """Existing control-plane refusal is unchanged."""
        from lucent.db.api_key import ADMIN_ORGS_SCOPE

        responses = await self._invoke(inner_app, [ADMIN_ORGS_SCOPE])

        assert inner_app._calls == []
        assert responses[0]["status"] == 403
        assert b"instance admin API" in responses[1]["body"]

    def test_allowed_and_rest_only_scope_sets_are_disjoint(self):
        """A scope deliberately allowed on MCP must not be REST-only.

        Guards the `remote-session` invariant against a future edit that adds
        it to the deny set "for symmetry" and silently breaks remote dev.
        """
        from lucent.db.api_key import MCP_ALLOWED_SCOPES, MCP_REST_ONLY_SCOPES

        assert MCP_ALLOWED_SCOPES.isdisjoint(MCP_REST_ONLY_SCOPES)


def _script_hard_deny_probe_names():
    """Every hard-deny tool name, for the parametrized refusal test."""
    from lucent.llm.script_tool_access import SCRIPT_TOOL_HARD_DENY_TOOLS

    return sorted(SCRIPT_TOOL_HARD_DENY_TOOLS)


class TestScriptToolAccessMiddleware:
    """A `script-tool-access` key may call only its task's declared tools.

    Unit tests: the task lookup and the audit writer are stubbed, so the
    middleware's decision, refusal text, and audit payload are proven without
    a database. The key record comes from request context, mirroring what
    `MCPAuthMiddleware` threads in from the verified API-key row.
    """

    def _key_info(self, task_id, *, scopes=("script-tool-access",)):
        return {
            "id": uuid4(),
            "user_id": uuid4(),
            "organization_id": uuid4(),
            "name": f"script-tool-{task_id}-deadbeef",
            "scopes": list(scopes),
            "memory_scope": "user",
            "memory_scope_user_id": uuid4(),
        }

    def _ctx(self, tool_name=None, arguments=None, method="tools/call"):
        if method == "tools/call":
            params = {"name": tool_name, "arguments": arguments or {}}
        else:
            params = {}
        return ServerRequestContext(
            session=None,
            lifespan_context=None,
            protocol_version="2025-06-18",
            method=method,
            params=params,
        )

    def _task(self, task_id, tools, **extra):
        config = {"source": "inline"}
        if tools is not None:
            config["tool_access"] = {"tools": list(tools)}
        return {
            "id": task_id,
            "organization_id": uuid4(),
            "request_id": uuid4(),
            "execution_config": config,
            **extra,
        }

    def _task_with_raw_config(self, task_id, config):
        """A task carrying ``execution_config`` exactly as the row holds it.

        Script task rows read back from the database with ``execution_config``
        as a JSON *string* (the insert passes ``json.dumps(...)`` into a jsonb
        column), so the declaration tests must hand the middleware the raw
        value the repository returns.
        """
        return {
            "id": task_id,
            "organization_id": uuid4(),
            "request_id": uuid4(),
            "execution_config": config,
        }

    async def _invoke(
        self,
        *,
        key_info,
        task,
        tool_name=None,
        method="tools/call",
        arguments=None,
        call_result=None,
        call_raises=None,
        audit_raises=None,
    ):
        calls = []

        async def call_next(ctx):
            calls.append(ctx)
            if call_raises is not None:
                raise call_raises
            if call_result is not None:
                return call_result
            return CallToolResult(
                content=[TextContent(type="text", text='{"ok": true}')],
                is_error=False,
            )

        repo = MagicMock()
        repo.get_task = AsyncMock(return_value=task)
        audit = MagicMock()
        audit.log_tool_call = AsyncMock(side_effect=audit_raises, return_value={})

        from lucent.auth import set_current_api_key_info
        from lucent.llm.script_tool_access import ScriptToolAccessMiddleware

        result = None
        raised = None
        set_current_api_key_info(key_info)
        try:
            with (
                patch("lucent.db.get_pool", AsyncMock(return_value=object())),
                patch("lucent.db.requests.RequestRepository", return_value=repo),
                patch("lucent.db.tool_audit.ToolAuditRepository", return_value=audit),
            ):
                result = await ScriptToolAccessMiddleware()(
                    self._ctx(tool_name, arguments=arguments, method=method), call_next
                )
        except Exception as exc:  # captured so callers can assert propagation
            raised = exc
        finally:
            set_current_api_key_info(None)

        return SimpleNamespace(
            result=result, raised=raised, calls=calls, repo=repo, audit=audit
        )

    @staticmethod
    def _is_error(result):
        return bool(getattr(result, "isError", getattr(result, "is_error", False)))

    @staticmethod
    def _text(result):
        return result.content[0].text

    async def test_declared_tool_succeeds(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, ["search_memories"]),
            tool_name="search_memories",
        )

        assert len(out.calls) == 1
        assert not self._is_error(out.result)
        out.audit.log_tool_call.assert_awaited_once()
        assert out.audit.log_tool_call.await_args.kwargs["status"] == "success"

    async def test_string_encoded_config_declaration_is_parsed(self):
        """A declaration in a string-encoded ``execution_config`` is honoured.

        Every script task row reads back this way, so the declared tool must be
        allowed rather than default-denied as if the task declared nothing.
        """
        task_id = uuid4()
        config = json.dumps(
            {"source": "inline", "tool_access": {"tools": ["search_memories"]}}
        )

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task_with_raw_config(task_id, config),
            tool_name="search_memories",
        )

        assert len(out.calls) == 1
        assert not self._is_error(out.result)
        out.audit.log_tool_call.assert_awaited_once()
        assert out.audit.log_tool_call.await_args.kwargs["status"] == "success"

    async def test_string_encoded_config_undeclared_tool_still_refused(self):
        """Unwrapping the string must not turn the declaration into a blanket allow."""
        task_id = uuid4()
        config = json.dumps(
            {"source": "inline", "tool_access": {"tools": ["search_memories"]}}
        )

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task_with_raw_config(task_id, config),
            tool_name="delete_memory",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        text = self._text(out.result)
        assert "delete_memory" in text
        assert "search_memories" in text

    async def test_dict_config_declaration_is_still_parsed(self):
        """A dict ``execution_config`` keeps working, so the fix is not string-only."""
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task_with_raw_config(
                task_id,
                {"source": "inline", "tool_access": {"tools": ["search_memories"]}},
            ),
            tool_name="search_memories",
        )

        assert len(out.calls) == 1
        assert not self._is_error(out.result)

    @pytest.mark.parametrize(
        "config",
        [
            "{not json",
            "",
            "   ",
            '{"tool_access": {"tools": ["search_memories"]}',
        ],
    )
    async def test_malformed_string_config_is_default_denied(self, config):
        """Malformed JSON must default-deny with the existing refusal wording."""
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task_with_raw_config(task_id, config),
            tool_name="search_memories",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        assert "has no tool_access declaration" in self._text(out.result)
        assert out.audit.log_tool_call.await_args.kwargs["status"] == "blocked"

    @pytest.mark.parametrize(
        "config",
        [
            '["search_memories"]',
            '"search_memories"',
            "null",
            "42",
            "true",
        ],
    )
    async def test_string_config_decoding_to_non_dict_is_default_denyed(self, config):
        """A string that decodes to a non-object must not widen access either."""
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task_with_raw_config(task_id, config),
            tool_name="search_memories",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        assert "has no tool_access declaration" in self._text(out.result)
        assert out.audit.log_tool_call.await_args.kwargs["status"] == "blocked"

    async def test_string_config_cannot_name_past_hard_deny(self):
        """A hard-denied tool is refused even when a string declaration names it."""
        task_id = uuid4()
        config = json.dumps({"tool_access": {"tools": ["create_task"]}})

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task_with_raw_config(task_id, config),
            tool_name="create_task",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        assert "unconditionally denied" in self._text(out.result)

    async def test_undeclared_tool_refused_naming_declaration_and_tool(self):
        from lucent.db.tool_audit import classify_tool_result

        task_id = uuid4()
        key = self._key_info(task_id)

        out = await self._invoke(
            key_info=key,
            task=self._task(task_id, ["search_memories"]),
            tool_name="delete_memory",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        text = self._text(out.result)
        assert "delete_memory" in text
        assert "tool_access declaration" in text
        assert str(task_id) in text
        assert "search_memories" in text

        # The refusal text must land as `blocked`, not the fallback `failed`.
        assert classify_tool_result(text, is_error=True)[0] == "blocked"
        kwargs = out.audit.log_tool_call.await_args.kwargs
        assert kwargs["status"] == "blocked"
        assert kwargs["failure_class"] == "blocked"
        assert kwargs["context"]["task_id"] == str(task_id)
        assert kwargs["context"]["api_key_id"] == key["id"]

    @pytest.mark.parametrize(
        "tool_name",
        [*_script_hard_deny_probe_names(), "grant_tool_to_agent"],
    )
    async def test_hard_deny_tool_refused_even_when_declared(self, tool_name):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, [tool_name]),
            tool_name=tool_name,
        )

        assert out.calls == []
        assert self._is_error(out.result)
        text = self._text(out.result)
        assert tool_name in text
        assert "declaration" in text
        assert out.audit.log_tool_call.await_args.kwargs["status"] == "blocked"

    async def test_non_script_caller_is_entirely_unaffected(self):
        """No scope, no policy, no audit — the previous behaviour exactly."""
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id, scopes=["read", "write"]),
            task=self._task(task_id, ["search_memories"]),
            tool_name="delete_memory",  # would be refused for a script key
        )

        assert len(out.calls) == 1
        assert not self._is_error(out.result)
        assert out.repo.get_task.await_count == 0
        assert out.audit.log_tool_call.await_count == 0

    async def test_audit_row_carries_task_id_and_key_id(self):
        task_id = uuid4()
        key = self._key_info(task_id)

        out = await self._invoke(
            key_info=key,
            task=self._task(task_id, ["search_memories"]),
            tool_name="search_memories",
            arguments={"query": "hello"},
        )

        out.audit.log_tool_call.assert_awaited_once()
        kwargs = out.audit.log_tool_call.await_args.kwargs
        assert kwargs["context"]["task_id"] == str(task_id)
        assert kwargs["context"]["api_key_id"] == key["id"]
        assert kwargs["context"]["request_id"] is not None
        assert kwargs["input_payload"] == {"query": "hello"}
        assert kwargs["source"] == "mcp.script_tool_access"
        assert kwargs["metadata"]["script_task_id"] == str(task_id)

    async def test_audit_write_failure_does_not_fail_the_call(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, ["search_memories"]),
            tool_name="search_memories",
            audit_raises=RuntimeError("audit store unavailable"),
        )

        assert len(out.calls) == 1
        assert not self._is_error(out.result)
        out.audit.log_tool_call.assert_awaited_once()

    async def test_audit_write_failure_does_not_fail_a_refusal(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, ["search_memories"]),
            tool_name="delete_memory",
            audit_raises=RuntimeError("audit store unavailable"),
        )

        assert out.calls == []
        assert self._is_error(out.result)
        out.audit.log_tool_call.assert_awaited_once()

    async def test_task_without_declaration_is_default_denied(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, tools=None),
            tool_name="search_memories",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        assert "no tool_access declaration" in self._text(out.result)

    async def test_unresolvable_task_is_default_denied(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=None,
            tool_name="search_memories",
        )

        assert out.calls == []
        assert self._is_error(out.result)
        assert out.audit.log_tool_call.await_args.kwargs["status"] == "blocked"

    async def test_task_lookup_exception_is_default_denied(self):
        task_id = uuid4()
        key = self._key_info(task_id)

        calls = []

        async def call_next(ctx):
            calls.append(ctx)

        repo = MagicMock()
        repo.get_task = AsyncMock(side_effect=RuntimeError("db down"))
        audit = MagicMock()
        audit.log_tool_call = AsyncMock(return_value={})

        from lucent.auth import set_current_api_key_info
        from lucent.llm.script_tool_access import ScriptToolAccessMiddleware

        set_current_api_key_info(key)
        try:
            with (
                patch("lucent.db.get_pool", AsyncMock(return_value=object())),
                patch("lucent.db.requests.RequestRepository", return_value=repo),
                patch("lucent.db.tool_audit.ToolAuditRepository", return_value=audit),
            ):
                result = await ScriptToolAccessMiddleware()(
                    self._ctx("search_memories"), call_next
                )
        finally:
            set_current_api_key_info(None)

        assert calls == []
        assert self._is_error(result)

    async def test_non_tools_call_is_untouched_for_script_key(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, ["search_memories"]),
            method="tools/list",
        )

        assert len(out.calls) == 1
        assert out.repo.get_task.await_count == 0
        assert out.audit.log_tool_call.await_count == 0

    async def test_tool_exception_is_audited_failed_then_propagates(self):
        task_id = uuid4()

        out = await self._invoke(
            key_info=self._key_info(task_id),
            task=self._task(task_id, ["search_memories"]),
            tool_name="search_memories",
            call_raises=RuntimeError("boom"),
        )

        assert isinstance(out.raised, RuntimeError)
        assert str(out.raised) == "boom"
        kwargs = out.audit.log_tool_call.await_args.kwargs
        assert kwargs["status"] == "failed"
        assert kwargs["failure_class"] == "RuntimeError"


class TestScriptToolAccessAuditIntegration:
    """The middleware's audit call really lands a row, in the test database.

    The unit tests above prove the payload handed to `log_tool_call`; this one
    exercises the repository insert too, because the product claim is about
    rows that exist — the `api_key_id` column has never been populated in
    production, so a payload-only assertion is not enough.
    """

    async def test_audit_row_carries_task_id_and_api_key_id(
        self, db_pool, test_user
    ):
        from lucent.auth import set_current_api_key_info
        from lucent.db import ApiKeyRepository
        from lucent.llm.script_tool_access import ScriptToolAccessMiddleware

        org = str(test_user["organization_id"])
        user = str(test_user["id"])
        async with db_pool.acquire() as conn:
            # `created_by` is deliberately NULL: the shared `clean_test_data`
            # fixture deletes users before organizations, and a request that
            # references the test user would block that delete. The key and
            # task still carry the tenant binding the test exercises.
            request_id = await conn.fetchval(
                """INSERT INTO requests (title, organization_id)
                   VALUES ($1, $2::uuid) RETURNING id""",
                "script tool access audit test",
                org,
            )
            task_id = await conn.fetchval(
                """INSERT INTO tasks
                       (request_id, title, organization_id, task_kind,
                        execution_config)
                   VALUES ($1, $2, $3::uuid, 'script', $4) RETURNING id""",
                request_id,
                "declared script task",
                org,
                {
                    "source": "inline",
                    "tool_access": {"tools": ["search_memories"]},
                },
            )

        key, _plain = await ApiKeyRepository(db_pool).create(
            user_id=test_user["id"],
            organization_id=test_user["organization_id"],
            name=f"script-tool-{task_id}-itest",
            scopes=["script-tool-access"],
            memory_scope_user_id=test_user["id"],
            memory_scope="user",
        )
        key_info = {
            "id": key["id"],
            "user_id": user,
            "organization_id": org,
            "name": f"script-tool-{task_id}-itest",
            "scopes": ["script-tool-access"],
            "memory_scope": "user",
            "memory_scope_user_id": user,
        }

        async def call_next(ctx):
            return CallToolResult(
                content=[TextContent(type="text", text='{"ok": true}')],
                is_error=False,
            )

        ctx = ServerRequestContext(
            session=None,
            lifespan_context=None,
            protocol_version="2025-06-18",
            method="tools/call",
            params={"name": "search_memories", "arguments": {"query": "x"}},
        )

        set_current_api_key_info(key_info)
        try:
            await ScriptToolAccessMiddleware()(ctx, call_next)
        finally:
            set_current_api_key_info(None)

        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT task_id, api_key_id, status, source
                   FROM tool_call_audit_log
                   WHERE api_key_id = $1::uuid""",
                key["id"],
            )

        assert row is not None, "no audit row was written for the script call"
        assert row["task_id"] == task_id
        assert row["api_key_id"] == key["id"]
        assert row["status"] == "success"
        assert row["source"] == "mcp.script_tool_access"
