"""Sandbox Manager — high-level API for sandbox lifecycle management."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from uuid import UUID

import asyncpg

from lucent.db.api_key import ApiKeyRepository
from lucent.memory_scope import MEMORY_SCOPE_USER
from lucent.sandbox.backend import SandboxBackend
from lucent.sandbox.models import (
    ExecResult,
    SandboxConfig,
    SandboxInfo,
    SandboxStatus,
)
from lucent.sandbox.output import OutputResult, SandboxOutputHandler
from lucent.settings import sandboxes_enabled

if TYPE_CHECKING:  # pragma: no cover - typing only
    from lucent.services.sandbox_reconcile import ReconcileResult, SandboxReconciler

logger = logging.getLogger(__name__)

# How often the idle-sweep background task runs (seconds).
_IDLE_SWEEP_INTERVAL = 30


class SandboxManager:
    """Manages sandbox lifecycle across backends.

    Persists sandbox records to the database so the UI can show
    all sandboxes (not just currently running ones).
    Delegates container operations to a SandboxBackend (Docker, Kubernetes).
    """

    def __init__(self, backend: SandboxBackend | None = None):
        self._backend = backend or self._default_backend()
        self._cleanup_tasks: dict[str, asyncio.Task] = {}
        self._sandbox_bridge_api_keys: dict[str, tuple[UUID, str | None]] = {}
        # Idle-timeout tracking: sandbox_id → monotonic timestamp of last activity
        self._last_activity: dict[str, float] = {}
        # Per-sandbox idle_timeout_seconds (0 = disabled)
        self._idle_timeout_config: dict[str, int] = {}
        # Credential expiry: sandbox_id → monotonic deadline (0 = no expiry)
        self._credential_expiry: dict[str, float] = {}
        self._idle_sweep_task: asyncio.Task | None = None
        # Reconciliation of the sandboxes table against live containers. The
        # reconciler is created lazily so a manager used only for its in-memory
        # helpers (unit tests) never touches the database.
        self._reconciler: SandboxReconciler | None = None
        self._reconcile_enabled = False

    @staticmethod
    def _default_backend() -> SandboxBackend:
        backend_type = os.environ.get("LUCENT_SANDBOX_BACKEND", "docker").strip().lower()
        if backend_type == "kubernetes":
            from lucent.sandbox.k8s_backend import KubernetesBackend

            return KubernetesBackend(
                namespace=os.environ.get("LUCENT_SANDBOX_K8S_NAMESPACE", "lucent-sandboxes"),
                kubeconfig=os.environ.get("LUCENT_SANDBOX_KUBECONFIG") or None,
            )
        if backend_type == "aci":
            from lucent.sandbox.aci_backend import AzureContainerInstancesBackend

            return AzureContainerInstancesBackend()
        if backend_type != "docker":
            # Fail closed: silently falling back to Docker would run sandboxes
            # on the wrong host, outside the VNet the operator configured.
            raise RuntimeError(
                f"Unknown LUCENT_SANDBOX_BACKEND={backend_type!r}; "
                "expected 'docker', 'kubernetes', or 'aci'"
            )
        from lucent.sandbox.docker_backend import DockerBackend

        return DockerBackend()

    async def _repo(self):
        """Lazy-load the DB repository."""
        from lucent.db import get_pool
        from lucent.db.sandbox import SandboxRepository

        pool = await get_pool()
        return SandboxRepository(pool)

    async def create(self, config: SandboxConfig) -> SandboxInfo:
        """Create a new sandbox, persist to DB, and start the container."""
        if config.organization_id and not sandboxes_enabled(
            organization_id=config.organization_id
        ):
            raise RuntimeError(
                "Sandboxes are disabled for this organization by the "
                "features.sandboxes_enabled setting"
            )

        # Monthly compute budget. One gate here covers every creation path —
        # agent task, script task, web, API, managed tool, and a reuse that
        # misses its reusable sandbox — because they all reach create().
        # Inert unless sandbox_limits.enabled and the org has a policy.
        await self._enforce_quota_admission(config)

        key_id: UUID | None = None
        effective_config, key_id, bridge_org_id = await self._prepare_bridge(config)

        # Create the container via backend. Backends normally turn failures
        # into a FAILED SandboxInfo, but cancellation (a BaseException) and
        # exceptions raised before the backend's own try/except escape here.
        # The freshly minted bridge key is not recorded anywhere yet, so a
        # leaked key would stay valid for timeout_seconds + 600 with no
        # owner able to revoke it. Always revoke it before re-raising.
        try:
            info = await self._backend.create(effective_config)
        except BaseException:
            if key_id:
                try:
                    await self._revoke_api_key(key_id, bridge_org_id)
                except BaseException:
                    # Never mask the original failure (and never swallow a
                    # second cancellation); the key will expire on its own.
                    logger.warning(
                        "Failed to revoke sandbox bridge key after create failure",
                        exc_info=True,
                    )
            raise

        if key_id and info.status != SandboxStatus.FAILED:
            self._sandbox_bridge_api_keys[info.id] = (key_id, bridge_org_id)

        # Persist to database
        try:
            repo = await self._repo()
            config_dict = asdict(effective_config)
            config_dict.pop("git_credentials", None)
            if "env_vars" in config_dict and isinstance(config_dict["env_vars"], dict):
                config_dict["env_vars"] = {
                    key: "***" for key in config_dict["env_vars"]
                }
            await repo.create(
                id=info.id,
                name=info.name,
                status=info.status.value,
                image=effective_config.image,
                repo_url=effective_config.repo_url,
                branch=effective_config.branch,
                config=config_dict,
                container_id=info.container_id,
                task_id=effective_config.task_id,
                request_id=effective_config.request_id,
                organization_id=effective_config.organization_id,
                created_by=effective_config.requesting_user_id,
                template_id=effective_config.template_id,
            )
            # Update status if ready or failed
            if info.status == SandboxStatus.READY:
                await repo.update_status(
                    info.id,
                    "ready",
                    container_id=info.container_id,
                    ready_at=info.ready_at,
                )
            elif info.status == SandboxStatus.FAILED:
                await repo.update_status(info.id, "failed", error=info.error)
        except Exception as e:
            logger.warning("Failed to persist sandbox %s to DB: %s", info.id[:12], e)

        # Schedule auto-destruction based on timeout
        if effective_config.timeout_seconds > 0 and info.status != SandboxStatus.FAILED:
            task = asyncio.create_task(
                self._auto_destroy(info.id, effective_config.timeout_seconds)
            )
            self._cleanup_tasks[info.id] = task
        if info.status == SandboxStatus.FAILED and key_id:
            await self._revoke_api_key(key_id, bridge_org_id)
            self._sandbox_bridge_api_keys.pop(info.id, None)

        # Record initial activity timestamp and idle-timeout config.
        if info.status != SandboxStatus.FAILED:
            now = time.monotonic()
            self._last_activity[info.id] = now
            idle_to = effective_config.idle_timeout_seconds
            if idle_to > 0:
                self._idle_timeout_config[info.id] = idle_to
            # Track credential expiry if git creds were injected.
            ttl = effective_config.git_credentials_ttl
            if effective_config.git_credentials and ttl > 0:
                self._credential_expiry[info.id] = now + ttl
            self._ensure_idle_sweep()

        return info

    async def _enforce_quota_admission(self, config: SandboxConfig) -> None:
        """Refuse a create that the organization's monthly budget forbids.

        Three separate early exits keep the local install byte-for-byte
        unchanged: the master switch off, no organization to charge, and the
        deployment-wide mode ``off``. In those cases no policy query runs at
        all. When a policy exists, the service short-circuits an organization
        with none (``has_policies``) before any consumption query.

        In-flight usage comes from the reconciliation sweep's confirmed-live
        set — never from ``sandboxes.status`` — so a stale ``ready`` row cannot
        inflate the figure. A refusal raises :class:`SandboxQuotaExceeded`
        before ``_prepare_bridge`` mints a key or ``_backend.create`` runs.
        """
        from lucent.services.sandbox_quota import (
            SandboxLimitService,
            get_sandbox_limit_service,
        )

        if not config.organization_id:
            return
        if not SandboxLimitService.is_enabled():
            return
        if not SandboxLimitService.enforcement_enabled():
            return

        service = await get_sandbox_limit_service()
        result = await service.admission_check(
            config.organization_id,
            config.requesting_user_id,
            float(config.cpu_limit or 0.0),
            live_sandbox_ids=self.confirmed_live_ids,
        )
        if not result.allowed:
            raise result.as_exception(
                organization_id=config.organization_id,
                user_id=config.requesting_user_id,
            )
        if result.warning:
            await self._emit_quota_warning(config, result)

    async def _emit_quota_warning(self, config: SandboxConfig, result) -> None:
        """Announce a warn-mode threshold crossing on the creating task.

        The service has already deduplicated the crossing, so this runs at most
        once per threshold and budget period. A create without a task (web,
        API, managed tool) has no task timeline to write to; the service's
        warning log remains the record.
        """
        if not config.task_id:
            return
        try:
            from lucent.db.requests import RequestRepository

            pool = await self._pool()
            await RequestRepository(pool).add_task_event(
                task_id=config.task_id,
                event_type="sandbox_quota_warning",
                detail=result.reason,
                metadata={
                    "used_cpu_hours": result.used,
                    "limit_cpu_hours": result.limit,
                    "percent": result.percent,
                    "resets_at": (
                        result.resets_at.isoformat() if result.resets_at else None
                    ),
                    "mode": result.mode,
                    "scope": result.scope_mode,
                    "level": result.warning,
                },
                org_id=config.organization_id,
            )
        except Exception:  # noqa: BLE001 — a notice must never fail a create
            logger.warning(
                "Failed to record sandbox quota warning for task %s",
                str(config.task_id)[:8],
                exc_info=True,
            )

    async def _enforce_hard_quota(self) -> None:
        """Destroy confirmed-live sandboxes that keep a ``hard`` org over budget.

        Runs only after a successful reconciliation, so the id set is the same
        one admission trusts. For each organization, every acting user's
        effective budget is checked; only an effective ``hard`` mode acts, and
        only on that user's confirmed-live sandboxes (or the whole org when the
        exhausted policy is org-wide). ``block_new`` deliberately leaves running
        work alone.
        """
        from lucent.db.sandbox_quota import SCOPE_INDIVIDUAL
        from lucent.services.sandbox_quota import (
            ENFORCEMENT_HARD,
            SandboxLimitService,
            get_sandbox_limit_service,
        )

        if not SandboxLimitService.is_enabled():
            return
        if not SandboxLimitService.enforcement_enabled():
            return
        rows = self.confirmed_live_rows
        if not rows:
            return

        service = await get_sandbox_limit_service()
        by_org: dict[str, dict[str, dict]] = {}
        for sandbox_id, row in rows.items():
            organization_id = row.get("organization_id")
            if organization_id:
                by_org.setdefault(str(organization_id), {})[sandbox_id] = row

        for organization_id, members in by_org.items():
            organization_ids = list(members)
            users = {
                (str(row["created_by"]) if row.get("created_by") else None)
                for row in members.values()
            }
            doomed: set[str] = set()
            for user_id in users:
                try:
                    result = await service.admission_check(
                        organization_id,
                        user_id,
                        0.0,
                        live_sandbox_ids=organization_ids,
                    )
                except Exception:  # noqa: BLE001 — the sweep must not die
                    logger.warning(
                        "Hard-mode quota check failed for org=%s user=%s",
                        organization_id,
                        user_id,
                        exc_info=True,
                    )
                    continue
                if result.allowed or result.mode != ENFORCEMENT_HARD:
                    continue
                if user_id is None and result.scope_mode == SCOPE_INDIVIDUAL:
                    # An individual pool with no user is not a per-person
                    # verdict: ``usage_for_month`` sums the whole org in that
                    # case, so acting on it would destroy every member's
                    # sandbox because one live row has no attribution. Leave
                    # the unattributed row alone; it still counts toward an
                    # org-wide policy, which is the only place it can be
                    # charged to someone.
                    logger.warning(
                        "Hard-mode quota: skipping unattributed sandboxes in "
                        "org=%s; an individual policy cannot assign them",
                        organization_id,
                    )
                    continue
                for sandbox_id, row in members.items():
                    row_user = (
                        str(row["created_by"]) if row.get("created_by") else None
                    )
                    if user_id is None or row_user == user_id:
                        doomed.add(sandbox_id)

            for sandbox_id in sorted(doomed):
                logger.warning(
                    "Sandbox compute limit (hard mode): destroying sandbox %s "
                    "for org=%s to stop further accrual",
                    sandbox_id[:12],
                    organization_id,
                )
                try:
                    await self.destroy(sandbox_id)
                except Exception:  # noqa: BLE001 — one failure must not stop the rest
                    logger.warning(
                        "Failed to destroy over-budget sandbox %s",
                        sandbox_id[:12],
                        exc_info=True,
                    )

    async def _prepare_bridge(
        self, config: SandboxConfig
    ) -> tuple[SandboxConfig, UUID | None, str | None]:
        """Strip caller-supplied bridge values and provision this task's bridge key.

        Bridge routing and credentials are Lucent-controlled. Shared by
        ``create`` and the reuse path so a reused sandbox's bridge ends up scoped
        exactly like a freshly created one.
        """
        effective_config = SandboxConfig(**asdict(config))
        for bridge_env_key in (
            "LUCENT_API_URL",
            "LUCENT_SANDBOX_MCP_API_KEY",
            "LUCENT_SANDBOX_MCP_ENABLED",
            "LUCENT_SANDBOX_TASK_ID",
            "LUCENT_SANDBOX_MCP_PORT",
        ):
            effective_config.env_vars.pop(bridge_env_key, None)

        if not effective_config.task_id:
            return effective_config, None, None

        key_id, raw_key, bridge_org_id = await self._create_task_scoped_api_key(
            effective_config
        )
        effective_config.env_vars = dict(effective_config.env_vars)
        effective_config.env_vars["LUCENT_API_URL"] = os.environ.get(
            "LUCENT_SANDBOX_BRIDGE_API_URL",
            "http://host.docker.internal:8766/api",
        )
        effective_config.env_vars["LUCENT_SANDBOX_MCP_API_KEY"] = raw_key
        effective_config.env_vars["LUCENT_SANDBOX_MCP_ENABLED"] = "1"
        effective_config.env_vars["LUCENT_SANDBOX_TASK_ID"] = effective_config.task_id
        effective_config.env_vars["LUCENT_SANDBOX_MCP_PORT"] = str(
            effective_config.mcp_bridge_port
        )
        return effective_config, key_id, bridge_org_id

    async def _rebind_bridge_for_task(
        self, sandbox_id: str, config: SandboxConfig
    ) -> bool:
        """Make a reused sandbox's bridge serve ``config``'s task.

        Reuse hands a live container to a later task, but the bridge sidecar in
        it still carries the *previous* task's id and scoped key — so the later
        task would quietly write events and memory links onto its predecessor.
        Rebuild the bridge for this task (or retire it when this task has none).

        Returns False when the sandbox cannot be safely handed over, in which
        case the caller creates a fresh sandbox.
        """
        effective, key_id, bridge_org_id = await self._prepare_bridge(config)
        if not await self._backend.rebind_bridge(sandbox_id, effective):
            if key_id:
                await self._revoke_api_key(key_id, bridge_org_id)
            return False

        previous = self._sandbox_bridge_api_keys.pop(sandbox_id, None)
        if previous:
            await self._revoke_api_key(*previous)
        if key_id:
            self._sandbox_bridge_api_keys[sandbox_id] = (key_id, bridge_org_id)
        return True

    async def get_or_create_for_request(
        self,
        config: SandboxConfig,
        *,
        sequence_order: int,
    ) -> tuple[SandboxInfo, bool]:
        """Return a compatible live sandbox for a later request task or create one.

        A sandbox is reusable only when the caller opts in, supplies request and
        organization linkage, and is at a later sequence level than the task
        that created it. This preserves a single mutable workspace without
        allowing parallel task batches to race inside the same container.

        **Attribution on reuse.** The usage ledger keys an interval on the
        sandbox id, so a reused container has exactly one interval and one
        attribution. We keep that attribution on the sandbox's original creator
        (the durable ``created_by`` column) rather than reassigning it to the
        later caller: reassigning would erase the first caller's consumption,
        and splitting the interval needs a schema change this path does not
        have. Cross-user reuse is therefore logged explicitly so it is never
        silent, and the ledger documents it as original-owner attribution.
        """
        if (
            config.reuse_within_request
            and config.request_id
            and config.organization_id
            and config.reuse_key
        ):
            try:
                repo = await self._repo()
                existing = await repo.find_reusable_for_request(
                    request_id=config.request_id,
                    organization_id=config.organization_id,
                    reuse_key=config.reuse_key,
                    before_sequence_order=sequence_order,
                )
                if existing:
                    sandbox_id = str(existing["id"])
                    live = await self.get_live(sandbox_id)
                    if live and live.status in {SandboxStatus.READY, SandboxStatus.RUNNING}:
                        if await self._rebind_bridge_for_task(sandbox_id, config):
                            self._log_reuse_attribution(existing, config, sandbox_id)
                            self._touch(sandbox_id)
                            return live, True
                        logger.info(
                            "Not reusing sandbox %s: its bridge belongs to another task",
                            sandbox_id[:12],
                        )
            except Exception as exc:
                logger.warning("Failed to look up reusable request sandbox: %s", exc)
        return await self.create(config), False

    @staticmethod
    def _log_reuse_attribution(
        existing: dict, config: SandboxConfig, sandbox_id: str
    ) -> None:
        """Warn when a reused sandbox crosses users.

        The interval will be attributed to ``existing['created_by']`` at
        teardown. When that is not the current caller, say so: silently charging
        the original owner for another member's work would be a correctness bug,
        and the ledger shape cannot split the interval.
        """
        original = existing.get("created_by")
        current = getattr(config, "requesting_user_id", None)
        if original and current and str(original) != str(current):
            logger.warning(
                "Sandbox %s created by user %s is being reused by user %s; "
                "the whole usage interval will be attributed to the original "
                "owner (per-user attribution is org-only for this reuse)",
                sandbox_id[:12],
                str(original)[:8],
                str(current)[:8],
            )

    async def exec(
        self,
        sandbox_id: str,
        command: str | list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 300,
    ) -> ExecResult:
        """Execute a command in a sandbox."""
        self._touch(sandbox_id)
        return await self._backend.exec(sandbox_id, command, cwd=cwd, env=env, timeout=timeout)

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        self._touch(sandbox_id)
        return await self._backend.read_file(sandbox_id, path)

    async def write_file(self, sandbox_id: str, path: str, content: bytes) -> None:
        self._touch(sandbox_id)
        return await self._backend.write_file(sandbox_id, path, content)

    async def list_files(self, sandbox_id: str, path: str = "/workspace") -> list[dict]:
        self._touch(sandbox_id)
        return await self._backend.list_files(sandbox_id, path)

    async def get(self, sandbox_id: str, organization_id: str | None = None) -> dict | None:
        """Get sandbox record from DB.

        User-facing callers (API/web routes, request tools) pass
        organization_id so another org's row is simply absent; the
        system-infra lifecycle paths keep the org-less lookup.
        """
        try:
            repo = await self._repo()
            return await repo.get(sandbox_id, organization_id)
        except Exception:
            logger.debug("Failed to get sandbox %s from DB", sandbox_id, exc_info=True)
            return None

    async def get_live(self, sandbox_id: str) -> SandboxInfo | None:
        """Get live container state from backend."""
        return await self._backend.get(sandbox_id)

    async def stop(self, sandbox_id: str) -> str:
        """Stop a sandbox, preserving state only where the backend can.

        Returns the resulting lifecycle status. A backend that cannot preserve
        sandbox state across a stop (the ``preserves_state = False`` capability
        flag, as with Azure Container Instances, where stopping a container
        group destroys its workspace) is torn down through ``destroy`` instead,
        so the returned status is ``"destroyed"`` and the bridge key, idle
        tracking, and database row are all cleaned up rather than left to
        expire. Backends without the flag are assumed to preserve state, which
        is the behaviour that existed before the capability was introduced.
        """
        preserves_state = bool(getattr(self._backend, "preserves_state", True))
        if not preserves_state:
            logger.info(
                "Backend cannot preserve sandbox %s across a stop; destroying it",
                sandbox_id[:12],
            )
            await self.destroy(sandbox_id)
            return "destroyed"

        await self._backend.stop(sandbox_id)
        try:
            repo = await self._repo()
            await repo.update_status(
                sandbox_id,
                "stopped",
                stopped_at=datetime.now(timezone.utc),
            )
        except Exception as e:
            logger.warning("Failed to update sandbox %s status: %s", sandbox_id[:12], e)
        # A stopped sandbox holds its reservation no longer. Closing here (and
        # again on destroy) is safe: the ledger's first-close-wins rule means the
        # later destroy cannot extend an interval that ended at the stop.
        await self._record_usage(sandbox_id, outcome="stopped")
        return "stopped"

    async def _record_usage(self, sandbox_id: str, *, outcome: str) -> None:
        """Close this sandbox's metered interval, best effort.

        Reads the start time and config from the database rather than process
        memory so a teardown in a different worker — or after a restart, when the
        in-memory maps are empty — still produces a correct interval.

        Never raises: a usage write must not be able to fail a teardown and
        leak a running container.
        """
        try:
            repo = await self._repo()
            row = await repo.get(sandbox_id)
            if not row:
                return
            config_json = row.get("config") or {}
            if isinstance(config_json, str):
                import json

                try:
                    config_json = json.loads(config_json)
                except ValueError:
                    config_json = {}

            started_at = row.get("ready_at") or row.get("created_at")
            if started_at is None:
                return

            from lucent.db import get_pool
            from lucent.services.usage import record_sandbox_usage

            # A lightweight stand-in for the SandboxConfig the ledger needs; the
            # DB row is the durable source and may outlive the object. User and
            # template attribution come from the operational columns, never from
            # the teardown process's memory: a sweeper in another worker (or
            # after a restart) must still attribute the interval correctly.
            class _ConfigView:
                organization_id = row.get("organization_id")
                task_id = config_json.get("task_id")
                request_id = config_json.get("request_id")
                cpu_limit = config_json.get("cpu_limit")
                memory_limit = config_json.get("memory_limit")
                disk_limit = config_json.get("disk_limit")
                name = config_json.get("name") or row.get("name")
                user_id = row.get("created_by")
                template_id = row.get("template_id")

            await record_sandbox_usage(
                await get_pool(),
                sandbox_id=sandbox_id,
                config=_ConfigView(),
                started_at=started_at,
                outcome=outcome,
            )
        except Exception:  # noqa: BLE001 — never fail teardown on a usage write
            logger.warning(
                "Failed to record usage for sandbox %s", sandbox_id[:12], exc_info=True
            )

    async def destroy(self, sandbox_id: str) -> None:
        """Permanently destroy a sandbox."""
        if sandbox_id in self._cleanup_tasks:
            self._cleanup_tasks[sandbox_id].cancel()
            del self._cleanup_tasks[sandbox_id]

        # Close the metered interval *before* the row is marked destroyed, so
        # the ledger can still read its start time and config. Done here rather
        # than in the backend because destroy() is the one path every teardown
        # funnels through (API, web, idle sweep, auto-destroy timer).
        await self._record_usage(sandbox_id, outcome="destroyed")

        # Clean up per-sandbox tracking.
        self._last_activity.pop(sandbox_id, None)
        self._idle_timeout_config.pop(sandbox_id, None)
        self._credential_expiry.pop(sandbox_id, None)

        try:
            bridge_key = self._sandbox_bridge_api_keys.pop(sandbox_id, None)
            if bridge_key:
                await self._revoke_api_key(*bridge_key)
            await self._backend.destroy(sandbox_id)
        except Exception as e:
            logger.warning("Backend destroy failed for %s: %s", sandbox_id[:12], e)

        try:
            repo = await self._repo()
            await repo.update_status(
                sandbox_id,
                "destroyed",
                destroyed_at=datetime.now(timezone.utc),
            )
        except Exception as e:
            logger.warning("Failed to update sandbox %s status: %s", sandbox_id[:12], e)

        logger.info("Destroyed sandbox: %s", sandbox_id[:12])

    async def process_output(
        self,
        *,
        sandbox_id: str,
        task_id: str,
        task_description: str,
        config: SandboxConfig,
        request_api,
        memory_api,
        log,
    ) -> OutputResult | None:
        """Process sandbox output_mode for a completed task."""
        handler = SandboxOutputHandler(
            manager=self,
            request_api=request_api,
            memory_api=memory_api,
            logger=log,
        )
        return await handler.process(
            sandbox_id=sandbox_id,
            task_id=task_id,
            task_description=task_description,
            config=config,
        )

    async def list_all(
        self,
        organization_id: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict:
        """List all sandboxes from DB."""
        try:
            repo = await self._repo()
            return await repo.list_all(
                organization_id=organization_id,
                limit=limit,
                offset=offset,
            )
        except Exception as e:
            logger.error("Failed to list sandboxes: %s", e, exc_info=True)
            return {
                "items": [],
                "total_count": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
            }

    async def list_active(
        self,
        organization_id: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict:
        """List non-destroyed sandboxes from DB."""
        try:
            repo = await self._repo()
            return await repo.list_active(
                organization_id=organization_id,
                limit=limit,
                offset=offset,
            )
        except Exception as e:
            logger.error("Failed to list active sandboxes: %s", e, exc_info=True)
            return {
                "items": [],
                "total_count": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
            }

    async def cleanup_all(self) -> int:
        """Destroy all managed sandboxes. Returns count destroyed."""
        live = await self._backend.list_all()
        count = 0
        for sb in live:
            try:
                await self.destroy(sb.id)
                count += 1
            except Exception as e:
                logger.warning("Failed to destroy sandbox %s: %s", sb.id, e)
        return count

    async def _auto_destroy(self, sandbox_id: str, timeout: int) -> None:
        """Auto-destroy a sandbox after its timeout expires."""
        try:
            await asyncio.sleep(timeout)
            logger.info(
                "Auto-destroying sandbox %s after %ds timeout",
                sandbox_id[:12],
                timeout,
            )
            await self.destroy(sandbox_id)
        except asyncio.CancelledError:
            logger.debug("Auto-destroy cancelled for sandbox %s (manual destroy)", sandbox_id[:12])

    # ------------------------------------------------------------------
    # Idle timeout & credential expiry
    # ------------------------------------------------------------------

    def touch(self, sandbox_id: str) -> None:
        """Refresh a sandbox's idle-timeout activity timestamp."""
        if sandbox_id in self._last_activity:
            self._last_activity[sandbox_id] = time.monotonic()

    def _touch(self, sandbox_id: str) -> None:
        """Backward-compatible internal alias for touch()."""
        self.touch(sandbox_id)

    def _ensure_idle_sweep(self) -> None:
        """Start the background idle-sweep task if it is not already running."""
        if self._idle_sweep_task is None or self._idle_sweep_task.done():
            self._idle_sweep_task = asyncio.create_task(self._idle_sweep_loop())

    async def _idle_sweep_loop(self) -> None:
        """Periodically destroy idle sandboxes and rotate expired credentials."""
        try:
            while True:
                await asyncio.sleep(_IDLE_SWEEP_INTERVAL)
                await self._sweep_once()
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Reconciliation: database rows vs. containers that really exist
    # ------------------------------------------------------------------

    def _get_reconciler(self) -> SandboxReconciler:
        if self._reconciler is None:
            from lucent.services.sandbox_reconcile import SandboxReconciler

            self._reconciler = SandboxReconciler(self._backend)
        return self._reconciler

    async def reconcile(self) -> ReconcileResult:
        """Reconcile the ``sandboxes`` table against live containers, once.

        Closes rows whose container is gone at zero duration, records and
        destroys abandoned containers, and refreshes ``confirmed_live_ids``.
        Backend failure is reported in the result, never raised, and changes
        nothing.
        """
        return await self._get_reconciler().reconcile()

    def start_background_sweep(self) -> None:
        """Start the idle sweep and enable reconciliation on every tick.

        Called once at process startup (API lifespan, daemon boot) so a process
        reconciles even if it never creates a sandbox itself.
        """
        self._reconcile_enabled = True
        self._ensure_idle_sweep()

    @property
    def confirmed_live_ids(self) -> frozenset[str] | None:
        """Sandbox ids the last successful reconciliation saw with a live container.

        ``None`` means no successful reconciliation has run in this process yet;
        callers must not read it as "nothing is live".
        """
        if self._reconciler is None:
            return None
        return self._reconciler.confirmed_live_ids

    @property
    def confirmed_live_rows(self) -> dict[str, dict] | None:
        """The DB rows behind :attr:`confirmed_live_ids`, keyed by sandbox id.

        Carries ``organization_id`` and ``created_by`` so hard-mode enforcement
        can evaluate the right budget without re-reading rows that the sweep
        already proved live. ``None`` has the same meaning as above.
        """
        if self._reconciler is None:
            return None
        return self._reconciler.confirmed_live_rows

    def is_confirmed_live(self, sandbox_id: str) -> bool | None:
        """Whether ``sandbox_id`` had a live container at the last sweep."""
        live = self.confirmed_live_ids
        if live is None:
            return None
        return sandbox_id in live

    async def _sweep_once(self) -> None:
        """Single sweep: check idle timeouts and credential TTLs."""
        now = time.monotonic()

        # Copy keys to avoid mutation during iteration.
        for sandbox_id, last in list(self._last_activity.items()):
            idle_limit = self._idle_timeout_config.get(sandbox_id, 0)
            if idle_limit > 0 and (now - last) >= idle_limit:
                logger.info(
                    "Idle timeout reached for sandbox %s (idle %.0fs >= limit %ds); destroying",
                    sandbox_id[:12], now - last, idle_limit,
                )
                try:
                    await self.destroy(sandbox_id)
                except Exception as exc:
                    logger.warning("Failed to idle-destroy sandbox %s: %s", sandbox_id[:12], exc)

        for sandbox_id, expiry in list(self._credential_expiry.items()):
            if now >= expiry:
                logger.info(
                    "Git credentials expired for sandbox %s; invalidating",
                    sandbox_id[:12],
                )
                await self._invalidate_git_credentials(sandbox_id)

        # Reconcile only when startup wiring enabled it. Unit-test managers that
        # drive _sweep_once directly stay database-free by default.
        if self._reconcile_enabled:
            try:
                result = await self.reconcile()
                if result.closed_count or result.orphan_count or result.failures:
                    logger.warning(
                        "Periodic sandbox reconciliation: %s", result.summary()
                    )
                # The confirmed-live set this sweep established is what makes
                # hard-mode destruction trustworthy: only real containers are
                # candidates. block_new never reaches this. A failed sweep keeps
                # the previous set, so only act on a successful observation.
                if result.ok:
                    await self._enforce_hard_quota()
            except Exception:  # noqa: BLE001 — a sweep must not kill the loop
                logger.warning(
                    "Periodic sandbox reconciliation failed", exc_info=True
                )

    async def _invalidate_git_credentials(self, sandbox_id: str) -> None:
        """Clear stored git credentials inside the sandbox container."""
        self._credential_expiry.pop(sandbox_id, None)
        try:
            # Clear git credential helper and any cached credentials.
            await self._backend.exec(
                sandbox_id,
                "git config --global --unset credential.helper 2>/dev/null || true; "
                "git credential-cache exit 2>/dev/null || true",
                timeout=10,
            )
            logger.info("Invalidated git credentials in sandbox %s", sandbox_id[:12])
        except Exception as exc:
            logger.warning(
                "Failed to invalidate git credentials in sandbox %s: %s", sandbox_id[:12], exc
            )

    async def _create_task_scoped_api_key(
        self, config: SandboxConfig
    ) -> tuple[UUID, str, str | None]:
        """Create a short-lived API key scoped for sandbox bridge operations."""
        pool = await self._pool()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=config.timeout_seconds + 600)

        daemon_user = await self._ensure_daemon_service_user(config.organization_id)
        org_id = daemon_user.get("organization_id")

        record, plain_key = await ApiKeyRepository(pool).create(
            user_id=UUID(str(daemon_user["id"])),
            organization_id=UUID(str(org_id)) if org_id else None,
            name=f"sandbox-task-{config.task_id}-{secrets.token_hex(4)}",
            scopes=["sandbox-memory", "sandbox-task-events"],
            expires_at=expires_at,
            memory_scope_user_id=(
                UUID(str(config.requesting_user_id)) if config.requesting_user_id else None
            ),
            memory_scope=MEMORY_SCOPE_USER if config.requesting_user_id else None,
        )
        return record["id"], plain_key, str(org_id) if org_id else None

    async def _revoke_api_key(
        self, key_id: UUID, organization_id: str | None
    ) -> None:
        pool = await self._pool()
        try:
            await ApiKeyRepository(pool).revoke_any(key_id, organization_id=organization_id)
        except Exception as e:
            logger.warning("Failed to revoke sandbox API key %s: %s", str(key_id)[:8], e)

    async def _pool(self) -> asyncpg.Pool:
        from lucent.db import get_pool

        return await get_pool()

    async def _ensure_daemon_service_user(self, organization_id: str | None) -> dict:
        pool = await self._pool()
        from lucent.db.pool import scoped_acquire_on

        async with scoped_acquire_on(
            pool,
            organization_id=organization_id,
            role="daemon",
        ) as conn:
            from lucent.daemon_identity import resolve_daemon_service_user

            return await resolve_daemon_service_user(conn, organization_id)


# Global singleton
_manager: SandboxManager | None = None


def get_sandbox_manager() -> SandboxManager:
    """Get or create the global SandboxManager instance."""
    global _manager
    if _manager is None:
        _manager = SandboxManager()
    return _manager
