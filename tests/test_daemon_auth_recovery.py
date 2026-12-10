from datetime import datetime, timedelta, timezone

import httpx
import pytest

import daemon.daemon as daemon_module
from daemon.api import key_verification as key_verification_module
from daemon.daemon import AuthFailureDetectedError, LucentDaemon
from daemon.runtime.module_proxy import RuntimeModuleProxy

#: Org id used by the per-org key tests.
ORG = "aaaaaaaa-1111-4111-8111-111111111111"


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code


def _patch_key_probe(monkeypatch, *, status_code: int | None = None, exc: Exception | None = None):
    """Replace key_verification's httpx client with a scripted probe."""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, *args, **kwargs):
            if exc is not None:
                raise exc
            return _FakeResponse(status_code)

    monkeypatch.setattr(key_verification_module.httpx, "AsyncClient", _Client)


def test_runtime_proxy_writes_to_live_daemon_module():
    proxy = RuntimeModuleProxy()
    sentinel = object()
    previous = getattr(daemon_module, "_test_runtime_proxy_value", sentinel)

    try:
        proxy._test_runtime_proxy_value = "updated"
        assert daemon_module._test_runtime_proxy_value == "updated"
    finally:
        if previous is sentinel:
            delattr(daemon_module, "_test_runtime_proxy_value")
        else:
            daemon_module._test_runtime_proxy_value = previous


@pytest.mark.asyncio
async def test_proactive_rotation_triggers_under_60_minutes(monkeypatch):
    daemon_module.MCP_API_KEY = "hs_test_key"
    daemon_module._current_key_db_id = "daemon-key-id"
    daemon_module._current_key_expires_at = datetime.now(timezone.utc) + timedelta(minutes=45)

    called: dict[str, object] = {}

    async def _verify(_api_key: str) -> bool:
        return True

    async def _recover(instance_id: str, *, force_rotate: bool = False) -> bool:
        called["instance_id"] = instance_id
        called["force_rotate"] = force_rotate
        return True

    monkeypatch.setattr(daemon_module, "_verify_api_key", _verify)
    monkeypatch.setattr(daemon_module, "_handle_auth_failure", _recover)

    ok = await daemon_module._verify_and_provision_key("inst-1")

    assert ok is True
    assert called["instance_id"] == "inst-1"
    assert called["force_rotate"] is True


@pytest.mark.asyncio
async def test_startup_replaces_inherited_user_scoped_key(monkeypatch):
    previous_key = daemon_module.MCP_API_KEY
    previous_key_id = daemon_module._current_key_db_id
    previous_expiry = daemon_module._current_key_expires_at
    provisioned_for: list[str] = []

    async def _unexpected_verify(_api_key: str) -> bool:
        raise AssertionError("Startup must not validate or adopt an inherited key")

    async def _provision(instance_id: str, organization_id: str | None = None) -> str:
        provisioned_for.append(instance_id)
        # Mirror the real provisioning step's recorded lifecycle state so
        # _key_for_org treats the result as reusable.
        daemon_module.daemon_keys._key_ids[str(organization_id)] = "daemon-key-id"
        return "hs_daemon_service_key"

    try:
        daemon_module.MCP_API_KEY = "hs_user_scoped_mcp_key"
        daemon_module._current_key_db_id = None
        daemon_module._current_key_expires_at = None
        monkeypatch.setattr(daemon_module, "_verify_api_key", _unexpected_verify)
        monkeypatch.setattr(daemon_module, "_provision_daemon_api_key", _provision)

        # One key per served org. The process credential is the service org's.
        async def _served() -> list[str]:
            return [ORG]

        monkeypatch.setattr(daemon_module, "_served_org_ids", _served)
        key = await daemon_module.ensure_valid_api_key("instance-startup")

        assert key == "hs_daemon_service_key"
        assert provisioned_for == ["instance-startup"]
        assert daemon_module.API_HEADERS["Authorization"] == "Bearer hs_daemon_service_key"
        assert daemon_module.api_headers_for(ORG)["Authorization"] == (
            "Bearer hs_daemon_service_key"
        ), "the org must be able to use the credential minted for it"
    finally:
        daemon_module.MCP_API_KEY = previous_key
        daemon_module._current_key_db_id = previous_key_id
        daemon_module._current_key_expires_at = previous_expiry


@pytest.mark.asyncio
async def test_untracked_valid_key_is_reprovisioned(monkeypatch):
    previous_key = daemon_module.MCP_API_KEY
    previous_key_id = daemon_module._current_key_db_id
    previous_expiry = daemon_module._current_key_expires_at
    recoveries: list[str] = []

    async def _verify(_api_key: str) -> bool:
        return True

    async def _recover(instance_id: str, *, force_rotate: bool = False) -> bool:
        assert force_rotate is False
        recoveries.append(instance_id)
        return True

    try:
        daemon_module.MCP_API_KEY = "hs_user_scoped_mcp_key"
        daemon_module._current_key_db_id = None
        daemon_module._current_key_expires_at = None
        monkeypatch.setattr(daemon_module, "_verify_api_key", _verify)
        monkeypatch.setattr(daemon_module, "_handle_auth_failure", _recover)

        assert await daemon_module._verify_and_provision_key("instance-recovery") is True
        assert recoveries == ["instance-recovery"]
    finally:
        daemon_module.MCP_API_KEY = previous_key
        daemon_module._current_key_db_id = previous_key_id
        daemon_module._current_key_expires_at = previous_expiry


def test_runtime_settings_refresh_preserves_daemon_service_key(monkeypatch):
    previous_key = daemon_module.MCP_API_KEY

    def _unexpected_runtime_key() -> str:
        raise AssertionError("Runtime settings must not replace the daemon service key")

    try:
        daemon_module.MCP_API_KEY = "hs_daemon_service_key"
        monkeypatch.setattr(
            daemon_module.runtime_settings,
            "daemon_mcp_api_key",
            _unexpected_runtime_key,
        )

        daemon_module._refresh_config_from_runtime_settings()

        assert daemon_module.MCP_API_KEY == "hs_daemon_service_key"
    finally:
        daemon_module.MCP_API_KEY = previous_key


@pytest.mark.asyncio
async def test_heartbeat_retries_after_key_recovery(monkeypatch):
    daemon = LucentDaemon()
    daemon.instance_id = "instance-heartbeat-recovery"

    verify_results = iter((True, True))
    verify_calls = 0
    heartbeat_results = iter((None, {"status": "active"}))
    heartbeat_calls = 0

    async def _verify_and_provision(
        _instance_id: str, *, organization_id: str | None = None
    ) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return next(verify_results)

    async def _update_heartbeat(organization_id: str | None = None):
        nonlocal heartbeat_calls
        heartbeat_calls += 1
        return next(heartbeat_results)

    # Heartbeats are per served org: this process serves exactly one here.
    async def _scheduled_orgs() -> list[str]:
        return [ORG]

    monkeypatch.setattr(daemon_module, "_verify_and_provision_key", _verify_and_provision)
    monkeypatch.setattr(daemon, "_update_heartbeat", _update_heartbeat)
    monkeypatch.setattr(daemon, "_scheduled_org_ids", _scheduled_orgs)

    assert await daemon._heartbeat_once() is True
    assert verify_calls == 2
    assert heartbeat_calls == 2


@pytest.mark.asyncio
async def test_heartbeat_does_not_send_without_valid_key(monkeypatch):
    daemon = LucentDaemon()
    daemon.instance_id = "instance-heartbeat-no-key"
    heartbeat_calls = 0

    async def _verify_and_provision(
        _instance_id: str, *, organization_id: str | None = None
    ) -> bool:
        return False

    async def _update_heartbeat(organization_id: str | None = None):
        nonlocal heartbeat_calls
        heartbeat_calls += 1
        return {"status": "active"}

    async def _scheduled_orgs() -> list[str]:
        return [ORG]

    monkeypatch.setattr(daemon_module, "_verify_and_provision_key", _verify_and_provision)
    monkeypatch.setattr(daemon, "_update_heartbeat", _update_heartbeat)
    monkeypatch.setattr(daemon, "_scheduled_org_ids", _scheduled_orgs)

    assert await daemon._heartbeat_once() is False
    assert heartbeat_calls == 0


def test_detects_mcp_auth_failure_from_tool_error_response():
    daemon = LucentDaemon()
    payload = (
        '{"jsonrpc":"2.0","error":{"code":-32001,'
        '"message":"Unauthorized: Invalid or expired credentials"},"id":null}'
    )

    assert daemon._is_mcp_auth_failure_message(payload) is True
    assert daemon._is_mcp_auth_failure_message("tool failed with timeout") is False


@pytest.mark.asyncio
async def test_run_session_remints_scoped_memory_key_after_auth_failure(monkeypatch):
    daemon = LucentDaemon()
    daemon.instance_id = "instance-retry-once"
    # Seed via monkeypatch, never a bare assignment: this module state is
    # shared process-wide and a leaked carrier corrupts later test files.
    monkeypatch.setattr(daemon_module, "MCP_CONFIG", {
        "memory-server": {
            "type": "http",
            "url": "http://mcp",
            "headers": {"Authorization": "Bearer old-key"},
            "tools": ["*"],
        }
    })

    call_count = {"n": 0}
    seen_headers: list[str] = []
    seen_scope_headers: list[dict[str, str]] = []

    async def _inner(
        session_name, _system, _prompt, model=None, mcp_config_override=None, **_kwargs
    ):
        call_count["n"] += 1
        if mcp_config_override and mcp_config_override.get("memory-server"):
            headers = mcp_config_override["memory-server"]["headers"]
            seen_headers.append(headers["Authorization"])
            seen_scope_headers.append(
                {
                    "scope": headers.get("X-Lucent-Memory-Scope"),
                    "scope_user": headers.get("X-Lucent-Memory-Scope-User-Id"),
                    "org_id": headers.get("X-Lucent-Org-Id"),
                }
            )
        if call_count["n"] == 1:
            raise AuthFailureDetectedError("Unauthorized: Invalid or expired credentials")
        daemon._session_terminal_outcomes[session_name] = {
            "completed": True,
            "error": None,
        }
        return "ok"

    recover_calls = {"n": 0}

    async def _recover(_instance_id: str, *, force_rotate: bool = False) -> bool:
        recover_calls["n"] += 1
        monkeypatch.setattr(daemon_module, "MCP_CONFIG", {
            "memory-server": {
                "type": "http",
                "url": "http://mcp",
                "headers": {"Authorization": "Bearer new-key"},
                "tools": ["*"],
            }
        })
        return True

    mint_calls: list[dict[str, object]] = []

    async def _mint(**kwargs):
        mint_calls.append(kwargs)
        return "hs_scoped_new"

    async def _allow_model(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_run_session_inner", _inner)
    monkeypatch.setattr(daemon_module, "_handle_auth_failure", _recover)
    monkeypatch.setattr(daemon_module, "_mint_scoped_api_key", _mint)
    monkeypatch.setattr(
        daemon_module, "_assert_model_accessible_by_user", _allow_model
    )

    result = await daemon.run_session(
        "auth-recovery-test",
        "system",
        "prompt",
        model="test-model",
        audit_context={"organization_id": "org-1", "user_id": "user-1"},
        mcp_config_override={
            "memory-server": {
                "type": "http",
                "url": "http://mcp",
                "headers": {
                    "Authorization": "Bearer old-key",
                    "X-Lucent-Memory-Scope": "user",
                    "X-Lucent-Memory-Scope-User-Id": "user-1",
                    "X-Lucent-Org-Id": "org-1",
                },
                "tools": ["*"],
            },
            "other": {"type": "http", "url": "http://other"},
        },
    )

    assert result == "ok"
    assert call_count["n"] == 2
    assert recover_calls["n"] == 0
    assert seen_headers == ["Bearer old-key", "Bearer hs_scoped_new"]
    assert seen_scope_headers == [
        {"scope": "user", "scope_user": "user-1", "org_id": "org-1"},
        {"scope": "user", "scope_user": "user-1", "org_id": "org-1"},
    ]
    assert mint_calls == [
        {
            "memory_scope": "user",
            "memory_scope_user_id": "user-1",
            "org_id": "org-1",
            "ttl_minutes": 60,
        }
    ]


@pytest.mark.asyncio
async def test_run_session_refuses_unscoped_memory_override_after_auth_failure(
    monkeypatch,
):
    daemon = LucentDaemon()
    daemon.instance_id = "instance-refuse-unscoped"

    call_count = {"n": 0}

    async def _inner(_name, _system, _prompt, model=None, mcp_config_override=None, **_kwargs):
        call_count["n"] += 1
        raise AuthFailureDetectedError("Unauthorized: Invalid or expired credentials")

    recover_calls = {"n": 0}

    async def _recover(_instance_id: str, *, force_rotate: bool = False) -> bool:
        recover_calls["n"] += 1
        return True

    async def _allow_model(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_run_session_inner", _inner)
    monkeypatch.setattr(daemon_module, "_handle_auth_failure", _recover)
    monkeypatch.setattr(
        daemon_module, "_assert_model_accessible_by_user", _allow_model
    )

    result = await daemon.run_session(
        "auth-unscoped-override-test",
        "system",
        "prompt",
        model="test-model",
        audit_context={"organization_id": "org-1", "user_id": "user-1"},
        mcp_config_override={
            "memory-server": {
                "type": "http",
                "url": "http://mcp",
                "headers": {"Authorization": "Bearer old-key"},
                "tools": ["*"],
            }
        },
    )

    assert result is None
    assert call_count["n"] == 1
    assert recover_calls["n"] == 0


@pytest.mark.asyncio
async def test_run_session_auth_retry_guard_prevents_infinite_loop(monkeypatch):
    daemon = LucentDaemon()
    daemon.instance_id = "instance-guard"

    async def _inner(_name, _system, _prompt, model=None, mcp_config_override=None, **_kwargs):
        raise AuthFailureDetectedError("Unauthorized: Invalid or expired credentials")

    recover_calls = {"n": 0}

    async def _recover(_instance_id: str, *, force_rotate: bool = False) -> bool:
        recover_calls["n"] += 1
        return True

    async def _allow_model(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_run_session_inner", _inner)
    monkeypatch.setattr(daemon_module, "_handle_auth_failure", _recover)
    monkeypatch.setattr(daemon_module, "_assert_model_accessible_by_user", _allow_model)

    result = await daemon.run_session(
        "auth-guard-test",
        "system",
        "prompt",
        model="test-model",
        audit_context={"organization_id": "org-1", "user_id": "user-1"},
    )

    assert result is None
    assert recover_calls["n"] == 1


@pytest.mark.asyncio
async def test_run_session_retries_once_after_empty_response(monkeypatch):
    daemon = LucentDaemon()
    attempts = {"count": 0}

    async def _inner(session_name, *_args, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return None
        daemon._session_terminal_outcomes[session_name] = {
            "completed": True,
            "error": None,
        }
        return "review decision"

    async def _allow_model(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_run_session_inner", _inner)
    monkeypatch.setattr(daemon_module, "_assert_model_accessible_by_user", _allow_model)

    result = await daemon.run_session(
        "empty-response-test",
        "system",
        "prompt",
        model="test-model",
        audit_context={"organization_id": "org-1", "user_id": "user-1"},
    )

    assert result == "review decision"
    assert attempts["count"] == 2


@pytest.mark.asyncio
async def test_run_session_rejects_text_without_completion_event(monkeypatch):
    daemon = LucentDaemon()

    async def _inner(*_args, **_kwargs):
        return "unfinished provider text"

    async def _allow_model(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_run_session_inner", _inner)
    monkeypatch.setattr(daemon_module, "_assert_model_accessible_by_user", _allow_model)

    result = await daemon.run_session(
        "unconfirmed-response-test",
        "system",
        "prompt",
        model="test-model",
        audit_context={"organization_id": "org-1", "user_id": "user-1"},
    )

    assert result is None
    assert daemon._session_terminal_outcomes["unconfirmed-response-test"] == {
        "completed": False,
        "error": "Provider returned a response without an explicit completion event",
    }


@pytest.mark.asyncio
async def test_run_session_stops_after_second_empty_response(monkeypatch):
    daemon = LucentDaemon()
    attempts = {"count": 0}

    async def _inner(*_args, **_kwargs):
        attempts["count"] += 1
        return None

    async def _allow_model(*_args, **_kwargs):
        return None

    monkeypatch.setattr(daemon, "_run_session_inner", _inner)
    monkeypatch.setattr(daemon_module, "_assert_model_accessible_by_user", _allow_model)

    result = await daemon.run_session(
        "empty-response-guard-test",
        "system",
        "prompt",
        model="test-model",
        audit_context={"organization_id": "org-1", "user_id": "user-1"},
    )

    assert result is None
    assert attempts["count"] == 2


@pytest.mark.asyncio
async def test_cognitive_cycle_keeps_preloop_verification(monkeypatch):
    daemon = LucentDaemon()
    daemon.instance_id = "instance-preloop"
    daemon.cycle_count = 0

    async def _get_org() -> str:
        return ORG

    async def _allow_gate(**_kwargs):
        from daemon.runtime.has_work_gate import GateDecision

        return GateDecision(gated=True, has_work=True, reason="has_work")

    monkeypatch.setattr(daemon, "_get_daemon_org_id", _get_org)
    monkeypatch.setattr(
        "daemon.runtime.has_work_gate.evaluate_org_gate", _allow_gate
    )

    verify_calls = {"n": 0}
    run_calls = {"n": 0}

    async def _verify_and_provision(_instance_id: str) -> bool:
        verify_calls["n"] += 1
        return True

    async def _check_adapt() -> None:
        return None

    async def _build_prompt() -> str:
        return "system"

    async def _run_session(*args, **kwargs):
        run_calls["n"] += 1
        return "done"

    monkeypatch.setattr(daemon_module, "_verify_and_provision_key", _verify_and_provision)
    monkeypatch.setattr(daemon, "_check_environment_adaptation", _check_adapt)
    monkeypatch.setattr(daemon_module, "build_cognitive_prompt", _build_prompt)
    monkeypatch.setattr(daemon, "run_session", _run_session)

    await daemon.run_cognitive_cycle()

    assert verify_calls["n"] == 1
    assert run_calls["n"] == 1


@pytest.mark.asyncio
async def test_classify_api_key_separates_rejection_from_transient(monkeypatch):
    """Only an explicit 401/403 is a rejection; a slow/failed probe is unknown."""
    _patch_key_probe(monkeypatch, status_code=200)
    assert (
        await key_verification_module.classify_api_key("hs_ok")
        == key_verification_module.KEY_VALID
    )

    _patch_key_probe(monkeypatch, status_code=401)
    assert (
        await key_verification_module.classify_api_key("hs_bad")
        == key_verification_module.KEY_REJECTED
    )
    assert await key_verification_module.is_api_key_rejected("hs_bad") is True

    _patch_key_probe(monkeypatch, exc=httpx.ReadTimeout("probe timed out"))
    assert (
        await key_verification_module.classify_api_key("hs_slow")
        == key_verification_module.KEY_UNKNOWN
    )
    # A transient probe timeout must never be treated as a rejection.
    assert await key_verification_module.is_api_key_rejected("hs_slow") is False


@pytest.mark.asyncio
async def test_transient_probe_failure_keeps_key_without_reprovisioning(monkeypatch):
    """Regression: a timed-out /api/search probe must not re-mint the key.

    The probe hits the heavy /api/search endpoint. When it times out (as it
    does under the daemon's own concurrent 60s loop ticks), the old code read
    that as an auth failure and re-provisioned a fresh 24h key every cycle —
    the "Auth failure detected — re-provisioning" loop. A transient probe
    result must leave the current key in place.
    """
    prev_key = daemon_module.MCP_API_KEY
    prev_id = daemon_module._current_key_db_id
    prev_exp = daemon_module._current_key_expires_at
    provisioned: list[str] = []

    async def _provision(instance_id: str) -> str:
        provisioned.append(instance_id)
        return "hs_reprovisioned"

    try:
        daemon_module.MCP_API_KEY = "hs_daemon_service_key"
        daemon_module._current_key_db_id = "daemon-key-id"
        daemon_module._current_key_expires_at = datetime.now(timezone.utc) + timedelta(
            hours=23
        )
        _patch_key_probe(monkeypatch, exc=httpx.ReadTimeout("probe timed out"))
        monkeypatch.setattr(daemon_module, "_provision_daemon_api_key", _provision)

        assert await daemon_module._verify_and_provision_key("instance-transient") is True
        assert provisioned == []
        assert daemon_module.MCP_API_KEY == "hs_daemon_service_key"
    finally:
        daemon_module.MCP_API_KEY = prev_key
        daemon_module._current_key_db_id = prev_id
        daemon_module._current_key_expires_at = prev_exp


@pytest.mark.asyncio
async def test_definitive_rejection_reprovisions_key(monkeypatch):
    """A real 401 from the server still rotates the key."""
    prev_key = daemon_module.MCP_API_KEY
    prev_id = daemon_module._current_key_db_id
    prev_exp = daemon_module._current_key_expires_at
    provisioned: list[str] = []

    async def _provision(instance_id: str, organization_id: str | None = None) -> str:
        provisioned.append(instance_id)
        daemon_module.daemon_keys._key_ids[str(organization_id)] = "new-daemon-key-id"
        return "hs_new_key"

    try:
        daemon_module.MCP_API_KEY = "hs_stale_key"
        daemon_module._KEY_BY_ORG[ORG] = "hs_stale_key"
        daemon_module.API_HEADERS_BY_ORG[ORG] = {"Authorization": "Bearer hs_stale_key"}
        daemon_module.daemon_keys._key_ids[ORG] = "daemon-key-id"
        _patch_key_probe(monkeypatch, status_code=401)
        monkeypatch.setattr(daemon_module, "_provision_daemon_api_key", _provision)

        async def _service_org(_conn=None):
            return (ORG, "Test Org")

        monkeypatch.setattr(daemon_module, "_resolve_service_org_conn", _service_org)

        assert (
            await daemon_module._verify_and_provision_key(
                "instance-rejected", organization_id=ORG
            )
            is True
        )
        assert provisioned == ["instance-rejected"]
        assert daemon_module.MCP_API_KEY == "hs_new_key"
    finally:
        daemon_module.MCP_API_KEY = prev_key
        daemon_module._current_key_db_id = prev_id
        daemon_module._current_key_expires_at = prev_exp
