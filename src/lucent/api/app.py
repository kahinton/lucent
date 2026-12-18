"""FastAPI application for the Lucent Admin API and Web Interface.

This module provides:
- REST API for memory management
- Web-based admin dashboard using Jinja2 + HTMX

The API and web interface run alongside the MCP server.
"""

import asyncio
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from lucent.api.routers import admin_lifecycle as admin_lifecycle_router
from lucent.api.routers import admin_models as admin_models_router
from lucent.api.routers import auth, export, memories, search
from lucent.api.routers import daemon_messages as daemon_messages_router
from lucent.api.routers import daemon_tasks as daemon_tasks_router
from lucent.api.system_schedules import (
    start_server_system_schedule_runner,
    stop_server_system_schedule_runner,
)
from lucent.db import close_db, init_db
from lucent.log_context import clear_log_context, set_request_id
from lucent.logging import get_correlation_id, get_logger, set_correlation_id
from lucent.mode import deployment_label
from lucent.rate_limit import get_rate_limiter
from lucent.secrets import initialize_secret_provider
from lucent.web.routes import router as web_router

# Get logger for this module
logger = get_logger("api.app")

# Path to static files directory
STATIC_DIR = Path(__file__).parent.parent / "web" / "static"

# MCP session manager - set by server.py before creating the app
_mcp_session_manager = None


def set_mcp_session_manager(session_manager):
    """Set the MCP session manager for lifecycle integration."""
    global _mcp_session_manager
    _mcp_session_manager = session_manager


def _instrument_otel(app: FastAPI) -> None:
    """Apply OTEL auto-instrumentation when enabled.

    Instruments FastAPI for automatic HTTP span creation. DB query tracing
    (asyncpg) is handled by the DB layer in pool.py during init_db().
    Safe to call when OTEL is disabled (no-op).
    """
    from lucent.telemetry import is_enabled

    if not is_enabled():
        return

    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(
            app,
            excluded_urls="health",  # skip /api/health from tracing
        )
        logger.info("OTEL: FastAPI instrumentation enabled")
    except Exception as e:
        logger.warning(f"OTEL: Failed to instrument FastAPI: {e}")


async def _sync_built_in_definitions():
    """Sync built-in skills and agents from .github/ into the database.

    Targets every real (user-facing) organization, not an arbitrarily-selected
    first row. On a clean database this no-ops until a user registers, at which
    point registration seeds that org directly.
    """
    from lucent.db.pool import clear_tenant_scope, set_tenant_scope

    set_tenant_scope(role="system")
    try:
        from lucent.builtin_definitions import sync_built_in_definitions_for_all_real_orgs
        from lucent.db import get_pool

        pool = await get_pool()
        await sync_built_in_definitions_for_all_real_orgs(pool)
    except Exception as e:
        logger.warning(f"Failed to sync built-in definitions: {e}")
    finally:
        clear_tenant_scope()


# Background task reference for the startup model-discovery sync. Kept at
# module level so lifespan shutdown can await/cancel it if it is still running.
_model_discovery_task: asyncio.Task | None = None
# Background sweep that drops idle rate-limit buckets so the in-process
# limiter cannot grow without bound on a long-running server.
_rate_limit_cleanup_task: asyncio.Task | None = None
_RATE_LIMIT_CLEANUP_INTERVAL_SECONDS = 300.0


async def _rate_limit_cleanup_loop() -> None:
    """Periodically drop expired rate-limit buckets."""
    from lucent.rate_limit import get_login_limiter, get_rate_limiter

    while True:
        await asyncio.sleep(_RATE_LIMIT_CLEANUP_INTERVAL_SECONDS)
        try:
            get_rate_limiter().cleanup_expired()
            get_login_limiter().cleanup_expired()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Rate-limit bucket cleanup failed", exc_info=True)


async def _sync_configured_model_providers(pool) -> None:
    """Refresh model registry rows from configured providers on startup."""
    enabled = os.environ.get("LUCENT_MODEL_DISCOVERY_ON_STARTUP", "true").lower()
    if enabled in {"0", "false", "no", "off"}:
        return
    started = time.monotonic()
    try:
        from lucent.model_discovery import ModelDiscoveryService

        service = ModelDiscoveryService(pool)
        result = await service.sync()
        elapsed = time.monotonic() - started
        if result.get("provider_count"):
            logger.info(
                "Model discovery synced %s models from %s configured provider(s) in %.2fs",
                result.get("upserted_count", 0),
                result.get("provider_count", 0),
                elapsed,
            )
        if result.get("errors"):
            logger.warning("Model discovery had provider errors: %s", result.get("errors"))
    except Exception as e:
        logger.warning("Model discovery startup sync failed: %s", e)


async def _start_model_discovery_task(pool) -> None:
    """Kick off the model-discovery sync without blocking startup.

    The server starts serving requests immediately; discovery continues in the
    background and reloads the runtime model registry when it finishes. The
    LUCENT_MODEL_DISCOVERY_ON_STARTUP kill-switch gates this the same way it
    gated the old blocking startup sync.
    """
    global _model_discovery_task

    async def _run() -> None:
        # System-infra boot context for the DB reads/writes. Bound inside
        # this task's own context — the task was created from unbound
        # context, so the scope cannot leak into request handling.
        from lucent.db.pool import clear_tenant_scope, set_tenant_scope

        set_tenant_scope(role="system")
        try:
            await _provision_coding_engine_clis()
            await _sync_configured_model_providers(pool)
            try:
                from lucent.model_registry import load_models_from_db

                await load_models_from_db(pool)
            except Exception:
                pass  # Registry keeps its current state (hardcoded fallback)
        finally:
            clear_tenant_scope()
        logger.info("Background model discovery complete")

    _model_discovery_task = asyncio.create_task(_run())


async def _provision_coding_engine_clis() -> None:
    """Fetch a coding engine's CLI at startup instead of on a user's first turn.

    The Copilot SDK downloads its runtime bundle on first use, buffering the ~87
    MB archive in memory. Doing that inside a request makes the first chat slow
    and, on a memory-constrained host, gets the process killed mid-download.
    Warming the cache here keeps it off the request path; a failure is logged and
    ignored, because the engine is simply unavailable until it succeeds.
    """
    try:
        from lucent.llm.copilot_engine import copilot_cli_status, ensure_copilot_cli

        ready, detail = copilot_cli_status()
        if ready:
            await asyncio.to_thread(ensure_copilot_cli)
            logger.info("Copilot CLI ready: %s", detail)
        else:
            logger.warning("Copilot CLI unavailable: %s", detail)
    except Exception as exc:  # noqa: BLE001 — never block startup on this
        logger.warning("Copilot CLI provisioning skipped: %s", exc)


# Known insecure default values that must not be used in production.
_INSECURE_DEFAULTS = {
    "LUCENT_SECRET_KEY": "lucent-dev-secret-key-change-in-production",
    "POSTGRES_PASSWORD": "change-me-insecure-dev-password",
    "VAULT_TOKEN": "change-me-insecure-dev-root-token",
    "BAO_DEV_ROOT_TOKEN_ID": "change-me-insecure-dev-root-token",
}


def _check_security_defaults() -> None:
    """Emit warnings when insecure default credentials are detected.

    In team mode (multi-user), insecure defaults are treated as errors
    logged at CRITICAL level. In personal mode they produce warnings.

    Also notes when critical secrets will be managed by the configured secret
    provider instead of process environment variables.
    """
    import os

    mode = os.environ.get("LUCENT_MODE", "personal")
    issues: list[str] = []

    for var, insecure_value in _INSECURE_DEFAULTS.items():
        current = os.environ.get(var, "")
        if current == insecure_value:
            issues.append(var)

    secret_provider_configured = bool(
        os.environ.get("VAULT_TOKEN")
        or os.environ.get("VAULT_TOKEN_FILE")
        or os.environ.get("LUCENT_SECRET_KEY")
    )
    missing: list[str] = []
    if not os.environ.get("LUCENT_SIGNING_SECRET") and not secret_provider_configured:
        missing.append("LUCENT_SIGNING_SECRET or configured secret provider")

    if issues:
        msg = (
            "SECURITY: Insecure default values detected for: %s. "
            "These MUST be changed before production deployment. "
            "Generate strong values with: openssl rand -base64 32"
        )
        if mode == "team":
            logger.critical(msg, ", ".join(issues))
        else:
            logger.warning(msg, ", ".join(issues))

    if missing:
        msg = (
            "SECURITY: The following secrets are not set and no secret provider "
            "bootstrap appears configured; ephemeral random values may be used: %s. "
            "Configure OpenBao/Transit or set explicit production overrides."
        )
        if mode == "team":
            logger.critical(msg, ", ".join(missing))
        else:
            logger.warning(msg, ", ".join(missing))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan - startup and shutdown."""
    # Security: warn about insecure defaults at startup
    _check_security_defaults()

    # Startup: Initialize telemetry (no-op if OTEL_ENABLED is false)
    from lucent.telemetry import init_telemetry, shutdown_telemetry

    init_telemetry(service_name="lucent-api")
    _instrument_otel(app)

    # Startup: Initialize database pool
    import os

    database_url = os.environ.get("DATABASE_URL")
    started_system_schedule_runner = False
    if database_url:
        # When the container is explicitly self-bootstrapping, the database it
        # points at may never have been prepared — the extensions and the
        # lucent_daemon role are prerequisites migrations cannot create without
        # elevated rights. Ensure them first (idempotent; a no-op on a database
        # an administrator already prepared).
        from lucent.bootstrap import ensure_prerequisites, startup_bootstrap_enabled

        if startup_bootstrap_enabled():
            await ensure_prerequisites(database_url)

        await init_db(database_url)
        from lucent.db.pool import clear_tenant_scope, set_tenant_scope
        from lucent.web.live_events import live_event_broker

        # Boot-time DB setup runs outside any request, so it needs the
        # explicit system scope expected by scoped_acquire().
        set_tenant_scope(role="system")
        try:
            await live_event_broker.start(database_url)
            # Delegated-work reports: background task/request results are pushed
            # into the conversation that delegated them (card + reply), not just
            # polled for. Independent LISTEN connection on its own channel.
            from lucent.services.subagent_reports import subagent_report_service

            await subagent_report_service.start(database_url)
            # Server-owned chat turns: the executor owns each turn's asyncio
            # task, so a turn outlives the HTTP connection that submitted it.
            # It must run in this process (the interaction broker and engine
            # approvals are in-process).
            from lucent.services.chat_turns import chat_turn_executor

            await chat_turn_executor.start()
            from lucent.db import get_pool as _get_pool_for_secrets

            _secret_pool = await _get_pool_for_secrets()
            await initialize_secret_provider(_secret_pool)
            from lucent.auth_providers import initialize_signing_secret

            await initialize_signing_secret(_secret_pool)
            from lucent.settings import load_runtime_settings_from_db

            await load_runtime_settings_from_db(_secret_pool)

            # Env-driven first-run bootstrap (opt-in; no-op unless enabled and
            # no human user exists). Runs after the signing secret so a
            # self-provisioned instance has a stable cookie signer.
            from lucent.bootstrap import run_startup_bootstrap

            await run_startup_bootstrap(_secret_pool)
        finally:
            clear_tenant_scope()

    # Load model registry from database, then refresh it from providers in the
    # background so network discovery never blocks first-request serving.
    try:
        from lucent.db import get_pool as _get_pool

        _pool = await _get_pool()
        if _pool:
            # System-infra boot context: the background discovery task spawned
            # below must NOT inherit this scope (ContextVar copy), so the
            # scope is cleared around it.
            from lucent.db.pool import clear_tenant_scope, set_tenant_scope

            set_tenant_scope(role="system")
            try:
                from lucent.model_registry import load_models_from_db

                await load_models_from_db(_pool)
            finally:
                clear_tenant_scope()
            await _start_model_discovery_task(_pool)
    except Exception:
        pass  # Fall back to hardcoded registry

    # Sync built-in skills from .github/skills/ into the DB
    await _sync_built_in_definitions()

    # Startup reconciliation for server-owned chat turns. This must run once,
    # before the app accepts traffic, and only after the pool, secret provider,
    # runtime settings and model registry are ready (all initialized above).
    # Every turn left queued/running by the previous process ends this call
    # either resumed or finalized as interrupted — never still "generating".
    # A failure here is logged and must not stop the API from booting.
    if database_url:
        try:
            from lucent.db import get_pool as _get_pool_for_turns
            from lucent.services.chat_turns import chat_turn_executor

            _turns_pool = await _get_pool_for_turns()
            if _turns_pool is not None:
                await chat_turn_executor.reconcile_on_startup(_turns_pool)
        except Exception:
            logger.exception(
                "Chat turn startup reconciliation failed; the API will start, "
                "but leftover turns may not have been finalized"
            )

    # Reconcile the sandboxes table against the containers that actually exist,
    # then keep it reconciled on the idle sweep. A row whose container is gone
    # is closed at zero duration (it must never accrue phantom usage), an
    # abandoned container is recorded and destroyed, and the confirmed-live set
    # is refreshed for admission. A failure here is logged and must not stop the
    # API from booting.
    if database_url:
        try:
            from lucent.sandbox.manager import get_sandbox_manager

            _sandbox_manager = get_sandbox_manager()
            _reconcile_result = await _sandbox_manager.reconcile()
            _sandbox_manager.start_background_sweep()
            if _reconcile_result.closed_count or _reconcile_result.orphan_count:
                logger.warning(
                    "Sandbox startup reconciliation: %s", _reconcile_result.summary()
                )
        except Exception:
            logger.exception(
                "Sandbox startup reconciliation failed; the API will start, but "
                "stale sandbox rows may remain active"
            )

    # Start daemon-independent server-side system schedule runner. Boot
    # tenant context for the seeding/runner paths is managed inside
    # system_schedules (system-infra scope around DB work, cleared before
    # the runner task is created so background tasks never inherit it).
    if database_url:
        await start_server_system_schedule_runner()
        started_system_schedule_runner = True

    global _rate_limit_cleanup_task
    _rate_limit_cleanup_task = asyncio.create_task(_rate_limit_cleanup_loop())

    try:
        # Start MCP session manager if configured
        if _mcp_session_manager:
            async with _mcp_session_manager.run():
                yield
        else:
            yield
    finally:
        # Shutdown: stop the background model-discovery task if it is still
        # running, then the schedule runner, database pool, and telemetry.
        if _model_discovery_task is not None and not _model_discovery_task.done():
            _model_discovery_task.cancel()
            try:
                await _model_discovery_task
            except (asyncio.CancelledError, Exception):
                pass
        if _rate_limit_cleanup_task is not None and not _rate_limit_cleanup_task.done():
            _rate_limit_cleanup_task.cancel()
            try:
                await _rate_limit_cleanup_task
            except (asyncio.CancelledError, Exception):
                pass
        if started_system_schedule_runner:
            await stop_server_system_schedule_runner()
        from lucent.web.live_events import live_event_broker

        await live_event_broker.stop()
        from lucent.services.subagent_reports import subagent_report_service

        await subagent_report_service.stop()
        # Gracefully stop in-flight chat turns while the database pool is open:
        # each turn's event log drains and checkpoints its last completed step,
        # partial text is persisted, and the row is marked interrupted (the
        # next boot resumes from that checkpoint). Bounded by the executor's
        # shutdown budget so the container's stop timeout is not exceeded.
        from lucent.services.chat_turns import chat_turn_executor

        await chat_turn_executor.stop()
        # Close the process-wide file storage registry (and any Azure
        # credential/client it lazily created) before the process exits.
        from lucent.storage.providers import close_file_storage_registry

        await close_file_storage_registry()
        await close_db()
        shutdown_telemetry()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    from lucent import __version__

    app = FastAPI(
        title="Lucent Admin API",
        description="REST API for managing the Lucent memory system",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )

    # Configure CORS — default is no origins (safe); set LUCENT_CORS_ORIGINS explicitly
    cors_env = os.environ.get("LUCENT_CORS_ORIGINS", "")
    if cors_env == "*":
        logger.warning("=" * 72)
        logger.warning(
            "SECURITY WARNING: LUCENT_CORS_ORIGINS is set to '*' — "
            "this allows ANY origin to make cross-origin requests."
        )
        logger.warning(
            "Wildcard CORS exposes this instance's data to cross-origin "
            "attacks. Set explicit origins (e.g. 'http://localhost:8766')."
        )
        logger.warning("=" * 72)
    allowed_origins = [o for o in cors_env.split(",") if o] if cors_env and cors_env != "*" else []
    # Never allow credentials with wildcard — only when explicit origins are set
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=bool(allowed_origins),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def otel_http_metrics_middleware(request: Request, call_next):
        """Record HTTP request metrics when OTEL is enabled."""
        from lucent.telemetry import is_enabled

        if not is_enabled():
            return await call_next(request)

        import time

        from lucent.metrics import metrics

        start = time.monotonic()
        response = await call_next(request)
        duration = time.monotonic() - start

        attrs = {
            "method": request.method,
            "route": request.url.path,
            "status_code": response.status_code,
        }
        metrics.http_request_duration.record(duration, attrs)
        metrics.http_requests_total.add(1, attrs)

        if response.status_code >= 400:
            error_attrs = {
                "status_code": response.status_code,
                "error_category": "5xx" if response.status_code >= 500 else "4xx",
            }
            metrics.http_errors_total.add(1, error_attrs)

        return response

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        """Add security headers including nonce-based CSP to all responses."""
        import secrets

        # Generate a per-request nonce for inline scripts.  Templates
        # access it via ``request.state.csp_nonce``.
        nonce = secrets.token_urlsafe(24)
        request.state.csp_nonce = nonce

        response = await call_next(request)

        # Content-Security-Policy with nonce-based inline script protection.
        # 'unsafe-eval' is still required for the Tailwind CSS JIT compiler
        # (tailwindcss-3.4.17.js) which uses eval() at runtime.  When
        # Tailwind is replaced with a pre-built CSS build, remove it.
        csp = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self'; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        if "Content-Security-Policy" not in response.headers:
            response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        return response

    @app.middleware("http")
    async def review_badge_middleware(request: Request, call_next):
        """Attach approval and interaction attention counts for web templates."""
        request.state.pending_approval_count = 0
        request.state.user_interaction_count = 0
        request.state.definition_proposal_count = 0
        request.state.sandbox_proposal_count = 0
        request.state.user_file_unseen_count = 0
        request.state.capability_consent_count = 0

        # Only needed for web page rendering, not API/static/other methods.
        if request.method == "GET" and not request.url.path.startswith(("/api/", "/static/")):
            try:
                from lucent.auth_providers import SESSION_COOKIE_NAME, validate_session
                from lucent.db import get_pool

                session_token = request.cookies.get(SESSION_COOKIE_NAME)
                if session_token:
                    pool = await get_pool()
                    user = await validate_session(pool, session_token)
                    if user:
                        from lucent.web.routes._shared import get_user_context

                        effective_user = await get_user_context(request)
                        org_id = effective_user.organization_id
                        role_value = (
                            effective_user.role.value
                            if hasattr(effective_user.role, "value")
                            else str(effective_user.role)
                        )
                        from lucent.db.requests import RequestRepository

                        request_repo = RequestRepository(pool)
                        count = await request_repo.count_pending_approvals(
                            org_id=str(org_id),
                            requester_user_id=str(effective_user.id),
                            include_system=role_value in {"admin", "owner"},
                        )
                        from lucent.db.definitions import DefinitionRepository

                        definition_count = await DefinitionRepository(
                            pool
                        ).count_pending_proposals(
                            org_id=str(org_id),
                            requester_user_id=str(effective_user.id),
                            requester_role=role_value,
                        )
                        request.state.pending_approval_count = count
                        request.state.definition_proposal_count = definition_count or 0
                        # Capabilities other people attached to agents this user
                        # can use, awaiting an explicit approve/decline.
                        try:
                            request.state.capability_consent_count = (
                                await DefinitionRepository(
                                    pool
                                ).count_pending_capability_consents(
                                    str(org_id), str(effective_user.id)
                                )
                            )
                        except Exception:
                            request.state.capability_consent_count = 0
                        if role_value in {"admin", "owner"}:
                            from lucent.db.sandbox_template import SandboxTemplateRepository

                            request.state.sandbox_proposal_count = await SandboxTemplateRepository(
                                pool
                            ).count_proposed(str(org_id))
                        from lucent.db.files import UserFileRepository

                        request.state.user_file_unseen_count = (
                            await UserFileRepository(pool).count_unseen_files(
                                str(org_id), str(effective_user.id)
                            )
                        )
                        try:
                            from lucent.db.user_interactions import UserInteractionRepository

                            interaction_repo = UserInteractionRepository(pool)
                            request.state.user_interaction_count = (
                                await interaction_repo.count_attention_needed(
                                    org_id=str(org_id),
                                    user_id=str(effective_user.id),
                                )
                            )
                        except Exception:
                            request.state.user_interaction_count = 0
            except Exception:
                # Best-effort UI enhancement only — never block request on badge count.
                pass

        return await call_next(request)

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        """Bind request-scoped logging context for each HTTP request."""
        from lucent.telemetry import (
            bridge_correlation_id,
            is_enabled,
            sync_trace_to_correlation_id,
            unbind_correlation_id,
        )

        incoming_request_id = request.headers.get("X-Request-ID")
        request_id = incoming_request_id.strip() if incoming_request_id else ""
        if not request_id:
            request_id = str(uuid4())
        set_request_id(request_id)

        # Correlation ID remains OTEL trace-linked when possible; otherwise
        # use request_id for consistent request-level correlation.
        set_correlation_id(request_id)
        cid = request_id
        otel_token = None

        # When OTEL is active, extract trace_id as correlation ID
        if is_enabled():
            sync_trace_to_correlation_id()
            cid = get_correlation_id()
            if not cid:
                cid = set_correlation_id(request_id)

        # Bridge correlation ID into OTEL baggage and span attributes
        if is_enabled():
            otel_token = bridge_correlation_id()
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            # Clean up OTEL baggage + request-scoped contextvars.
            if otel_token is not None:
                unbind_correlation_id(otel_token)
            clear_log_context()
            set_correlation_id(None)

    @app.middleware("http")
    async def api_rate_limit_middleware(request: Request, call_next):
        """Apply per-key rate limiting to all /api/* endpoints.

        Uses the same RateLimiter singleton and LUCENT_RATE_LIMIT_PER_MINUTE
        config as the MCP rate limiting in server.py.
        """
        path = request.url.path
        if not path.startswith("/api/") or path == "/api/health":
            return await call_next(request)

        rate_limiter = get_rate_limiter()

        # Determine rate limit key: always include client IP to prevent
        # bypass via rotating Authorization header values (security fix).
        # For Bearer tokens, use the key prefix (stable per-key) + IP.
        from lucent.rate_limit import get_client_ip

        client_ip = get_client_ip(request)
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer ") and len(auth_header) > 18:
            # Use key prefix (e.g. "hs_XXXXXXXX") + IP to rate limit.
            # Same key from same IP shares a bucket; rotating bogus tokens
            # still hits the same IP-anchored bucket.
            key_prefix = auth_header[7:18]
            rate_key = f"api:{key_prefix}:{client_ip}"
        else:
            rate_key = f"api:ip:{client_ip}"

        rate_result = rate_limiter.check_rate_limit(rate_key)

        if not rate_result.allowed:
            logger.warning(
                "API rate limit exceeded: method=%s, key=%s, path=%s, retry_after=%s",
                request.method,
                rate_key[:20] + "...",
                path,
                rate_result.headers.get("Retry-After"),
            )
            return JSONResponse(
                status_code=429,
                content={"error": "Rate limit exceeded. Please slow down your requests."},
                headers=rate_result.headers,
            )

        response = await call_next(request)
        for name, value in rate_result.headers.items():
            response.headers[name] = value
        return response

    # Include core API routers
    # Export router must be registered before memories router to avoid
    # path conflicts with /{memory_id} routes
    app.include_router(export.router, prefix="/api/memories/export", tags=["Export"])
    app.include_router(memories.router, prefix="/api/memories", tags=["Memories"])
    app.include_router(search.router, prefix="/api/search", tags=["Search"])
    # Cheap, always-registered auth probe target (used by the daemon's own
    # periodic key verification). Must NOT be team-only so personal-mode
    # daemons can verify their key; see lucent.api.routers.auth.
    app.include_router(auth.router, prefix="/api/auth", tags=["Auth"])
    # First-party CLI authorization (device flow + PKCE loopback). Lives under
    # /api/auth/cli so the client's unauthenticated start/poll endpoints sit
    # next to the credential probe they precede.
    from lucent.api.routers import cli_auth as cli_auth_router

    app.include_router(
        cli_auth_router.router, prefix="/api/auth/cli", tags=["CLI Auth"]
    )
    app.include_router(
        daemon_tasks_router.router,
        prefix="/api/daemon/tasks",
        tags=["Daemon Tasks"],
    )
    app.include_router(
        daemon_messages_router.router,
        prefix="/api/daemon/messages",
        tags=["Daemon Messages"],
    )
    app.include_router(
        admin_models_router.router,
        prefix="/api/admin/models",
        tags=["Admin Models"],
    )
    app.include_router(
        admin_lifecycle_router.router,
        prefix="/api/admin/lifecycle",
        tags=["Admin Lifecycle"],
    )
    from lucent.api.routers import admin_engines as admin_engines_router

    app.include_router(
        admin_engines_router.router,
        prefix="/api/admin/engines",
        tags=["Admin Engines"],
    )
    from lucent.api.routers import admin_backends as admin_backends_router

    app.include_router(
        admin_backends_router.router,
        prefix="/api/admin/backends",
        tags=["Admin Backends"],
    )
    # Organization / multi-user API routers.
    #
    # These used to be mounted only when ``is_team_mode()`` was true, which made
    # a licensing/config setting decide whether a tenant could be administered:
    # in "personal" mode the whole surface 404'd, so a hyperadmin could not
    # provision or manage organizations at all. Access is now decided by the
    # caller's role (``HyperadminUser``, ``AdminUser``, permissions), which is
    # the only thing that should control it. An instance with no organizations
    # simply returns an empty list.
    from lucent.api.routers import access, audit, groups, organizations, users

    app.include_router(audit.router, prefix="/api/audit", tags=["Audit"])
    app.include_router(access.router, prefix="/api/access", tags=["Access"])
    app.include_router(users.router, prefix="/api/users", tags=["Users"])
    app.include_router(groups.router, prefix="/api", tags=["Groups"])
    app.include_router(
        organizations.router, prefix="/api/organizations", tags=["Organizations"]
    )

    # Instance catalog: the operator's tool-provisioning surface. Kept on its own
    # prefix because every route writes into another tenant's rows, which is a
    # different job from /api/definitions (tenant-authoring).
    from lucent.api.routers import instance_catalog

    app.include_router(
        instance_catalog.router,
        prefix="/api/organizations",
        tags=["Instance Catalog"],
    )

    # Include definitions management router
    from lucent.api.routers import definitions

    app.include_router(definitions.router, prefix="/api", tags=["Definitions"])

    # Include request tracking router
    from lucent.api.routers import files as files_router
    from lucent.api.routers import requests as requests_router
    from lucent.api.routers import usage as usage_router
    from lucent.api.routers import user_interactions as user_interactions_router

    app.include_router(requests_router.router, prefix="/api", tags=["Requests"])
    app.include_router(files_router.router, prefix="/api", tags=["Files"])
    app.include_router(usage_router.router, prefix="/api", tags=["Usage"])
    app.include_router(
        user_interactions_router.router,
        prefix="/api",
        tags=["User Interactions"],
    )

    # Include reviews router
    from lucent.api.routers import reviews as reviews_router

    app.include_router(reviews_router.router, prefix="/api", tags=["Reviews"])

    # Include schedule management router
    from lucent.api.routers import schedules as schedules_router

    app.include_router(schedules_router.router, prefix="/api", tags=["Schedules"])
    app.include_router(schedules_router.workflow_router, prefix="/api", tags=["Workflows"])

    # Include chat router
    from lucent.api.routers import chat as chat_router

    app.include_router(chat_router.router, prefix="/api", tags=["Chat"])

    # Include projects router
    from lucent.api.routers import projects as projects_router

    app.include_router(projects_router.router, prefix="/api", tags=["Projects"])

    # Include integrations routers
    from lucent.integrations.credential_router import router as credentials_router
    from lucent.integrations.router import admin_router as integrations_admin_router
    from lucent.integrations.router import webhook_router as integrations_webhook_router

    app.include_router(
        integrations_admin_router,
        prefix="/api/v1/integrations",
        tags=["Integrations"],
    )
    app.include_router(
        integrations_webhook_router,
        prefix="/integrations",
        tags=["Integrations - Webhooks"],
    )
    app.include_router(
        credentials_router,
        prefix="/api/v1/integrations",
        tags=["Credentials"],
    )

    # Include sandbox management router
    from lucent.api.routers import sandboxes as sandboxes_router

    app.include_router(sandboxes_router.router, prefix="/api/sandboxes", tags=["Sandboxes"])

    # Include remote instance management + Agent Control Protocol router.
    # ``router`` carries owner-facing CRUD; ``remote_protocol_router`` carries
    # the outbound-only claim/heartbeat endpoints the remote agent client
    # calls. Both live under /api so remote-agent keys are routed through the
    # deps allowlist.
    from lucent.api.routers import remotes as remotes_router

    app.include_router(remotes_router.router, prefix="/api/remotes", tags=["Remotes"])
    app.include_router(
        remotes_router.remote_protocol_router, prefix="/api", tags=["Remotes"]
    )

    # Include secret storage router
    from lucent.api.routers import secrets as secrets_router

    app.include_router(secrets_router.router, prefix="/api", tags=["Secrets"])

    # SCIM 2.0 directory provisioning. Authenticated by its own ``sc_`` bearer
    # tokens (not API keys) and scoped to the token's organization, so it is
    # mounted at the standard SCIM root rather than under /api.
    from lucent.api.routers import scim as scim_router

    app.include_router(scim_router.router, tags=["SCIM"])

    @app.exception_handler(scim_router.ScimAuthError)
    async def scim_auth_error_handler(
        request: Request, exc: scim_router.ScimAuthError
    ) -> Any:
        """Render SCIM authentication failures as SCIM error documents.

        Without this the shared HTTPException handler would return HTML, because
        a browser request is assumed for any non-``/api`` path — and an identity
        provider parsing HTML reports an unhelpful generic sync failure.
        """
        return exc.to_response()

    # Include web interface routes (excluded from API docs)
    app.include_router(web_router, include_in_schema=False)

    # Mount static files (logo, images, etc.)
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/api/health", include_in_schema=False)
    async def health_check() -> dict[str, str]:
        """Health check endpoint."""
        return {"status": "healthy"}

    def _is_web_request(request: Request) -> bool:
        """Check if the request is for the web UI (not API)."""
        path = request.url.path
        # /scim is a machine-facing API even though it is not under /api; an
        # identity provider must never receive an HTML error page.
        if path.startswith("/api/") or path.startswith("/mcp") or path.startswith("/scim/"):
            return False
        accept = request.headers.get("accept", "")
        return "text/html" in accept or not path.startswith("/api/")

    def _error_title(status_code: int) -> str:
        titles = {
            400: "Bad Request",
            403: "Forbidden",
            404: "Page Not Found",
            405: "Method Not Allowed",
            500: "Server Error",
        }
        return titles.get(status_code, "Something Went Wrong")

    from lucent.services.sandbox_quota import SandboxQuotaExceeded

    @app.exception_handler(SandboxQuotaExceeded)
    async def sandbox_quota_exceeded_handler(
        request: Request, exc: SandboxQuotaExceeded
    ):
        """Render a compute-budget refusal, mirroring the token convention.

        Every create path funnels through ``SandboxManager.create``, so one
        handler covers the REST API, direct web launches, and managed-tool
        runtimes. Machine callers get JSON plus the stable error-code header;
        browser requests get the normal error page with the same header.
        """
        headers = {"X-Lucent-Error-Code": exc.code}
        payload = {"detail": str(exc), **exc.as_dict()}
        if _is_web_request(request):
            from lucent.web.routes._shared import templates

            ctx = {
                "request": request,
                "status_code": 403,
                "title": "Sandbox Limit Reached",
                "detail": str(exc),
                "user": None,
                "is_admin": False,
                "deployment_label": deployment_label,
            }
            return templates.TemplateResponse(
                request,
                "error.html",
                ctx,
                status_code=403,
                headers=headers,
            )
        return JSONResponse(status_code=403, content=payload, headers=headers)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        """Render HTML error pages for web UI, JSON for API."""
        # Pass through redirects (3xx) — don't render error pages for them
        if 300 <= exc.status_code < 400:
            headers = getattr(exc, "headers", None) or {}
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=headers,
            )
        if _is_web_request(request):
            from lucent.web.routes._shared import templates

            ctx = {
                "request": request,
                "status_code": exc.status_code,
                "title": _error_title(exc.status_code),
                "detail": exc.detail or _error_title(exc.status_code),
                "user": None,
                "is_admin": False,
                "deployment_label": deployment_label,
            }
            return templates.TemplateResponse(
                request, "error.html", ctx, status_code=exc.status_code
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        """Handle unhandled exceptions — log detail, return generic error."""
        logger.error(
            "Unhandled exception on %s %s",
            request.method,
            request.url.path,
            exc_info=exc,
        )
        if _is_web_request(request):
            from lucent.web.routes._shared import templates

            ctx = {
                "request": request,
                "status_code": 500,
                "title": "Server Error",
                "detail": "An unexpected error occurred. Please try again.",
                "user": None,
                "is_admin": False,
                "deployment_label": deployment_label,
            }
            return templates.TemplateResponse(request, "error.html", ctx, status_code=500)
        return JSONResponse(
            status_code=500,
            content={"error": "Internal server error"},
        )

    return app


# Note: app instance is created by server.py main() via create_app().
# Do NOT create a module-level app instance here to avoid double initialization.
