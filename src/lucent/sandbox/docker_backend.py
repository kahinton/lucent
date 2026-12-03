"""Docker backend for sandbox execution."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import shlex
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import docker.errors

import docker
from lucent.sandbox.backend import SandboxBackend
from lucent.sandbox.bridge_runtime import (
    bridge_command,
    bridge_env,
    bridge_image,
    bridge_port,
    mcp_enabled,
    primary_env,
)
from lucent.sandbox.devcontainer import DevcontainerConfig, detect_devcontainer
from lucent.sandbox.models import (
    ExecResult,
    SandboxConfig,
    SandboxInfo,
    SandboxStatus,
    allowlist_enforcement_error,
)

logger = logging.getLogger(__name__)

# Label prefix for identifying Lucent-managed containers
LABEL_PREFIX = "io.lucent.sandbox"
_GIT_ASKPASS_PATH = "/tmp/lucent-git-askpass.sh"
_MEMORY_LIMIT_UNITS = {
    "m": 1_000_000,
    "g": 1_000_000_000,
    "t": 1_000_000_000_000,
}
# Docker only reports an exec's *host* pid, which is meaningless inside the
# container, so the exec wrapper records the container-namespace pid here.
_EXEC_PIDFILE_PREFIX = "/tmp/.lucent-exec-"
# How long to wait for a killed exec's output stream to finish draining.
_EXEC_DRAIN_GRACE_SECONDS = 5.0
# How long to wait for the wrapper to publish its pid before giving up on a kill.
_EXEC_PIDFILE_WAIT_SECONDS = 1.0
# Ports a sandbox may reach on the Docker *host* itself, i.e. on the gateway of
# the sandbox bridge network. An unrestricted ACCEPT for that address also
# exposes every port published on the host — Postgres on 5433, Ollama on
# 11434, socket proxies — so a direct `psql` from sandbox code would bypass the
# tool-authorization model entirely. Only Lucent's REST/MCP port is a
# legitimate destination for sandbox egress; DNS to the container resolver is
# accepted separately and is not affected by this list.
_HOST_GATEWAY_ALLOWED_PORTS: tuple[int, ...] = (8766,)


def _memory_limit_bytes(value: str) -> int | None:
    """Convert Docker-style decimal memory limits to bytes when recognized."""
    match = re.fullmatch(r"\s*(\d+)\s*([mgt])(?:b)?\s*", value.lower())
    if not match:
        return None
    return int(match.group(1)) * _MEMORY_LIMIT_UNITS[match.group(2)]


def _devcontainer_to_dict(dc: DevcontainerConfig) -> dict:
    """Serialize a DevcontainerConfig for storage in SandboxInfo."""
    return {
        "image": dc.image,
        "build": {
            "dockerfile": dc.build_dockerfile,
            "context": dc.build_context,
            "args": dc.build_args,
        } if dc.build_dockerfile else None,
        "features": dc.features or None,
        "lifecycle_commands": {
            "onCreateCommand": dc.on_create_command,
            "postCreateCommand": dc.post_create_command,
            "updateContentCommand": dc.update_content_command,
            "postStartCommand": dc.post_start_command,
            "postAttachCommand": dc.post_attach_command,
        },
        "environment": dc.merged_env or None,
        "forward_ports": dc.forward_ports or None,
        "remote_user": dc.remote_user,
    }


def _wrap_exec_command(command: str | list[str], pidfile: str) -> list[str]:
    """Wrap a command so it publishes its container-namespace pid.

    ``exec_inspect`` returns the process's pid in the *host* namespace, which
    cannot be signalled from inside the container. The shell Docker starts for
    an exec is its own process-group leader, and every descendant inherits that
    group, so recording ``$$`` is enough to kill the whole tree on timeout.

    The wrapper also removes the pidfile when the command exits normally.
    """
    quoted = shlex.quote(pidfile)
    prefix = f"trap 'rm -f {quoted}' EXIT; echo $$ > {quoted} 2>/dev/null || true; "
    if isinstance(command, list):
        # "$@" keeps argv exactly as supplied — no shell splitting.
        return ["sh", "-c", f'{prefix}"$@"', "sh", *command]
    return ["sh", "-c", f"{prefix}{command}"]


def _timeout_stderr(partial: str, timeout: int) -> str:
    """Append the timeout notice to whatever stderr was captured first."""
    notice = f"Command timed out after {timeout}s"
    if not partial:
        return notice
    separator = "" if partial.endswith("\n") else "\n"
    return f"{partial}{separator}{notice}"


class _ExecStream:
    """Drains a Docker exec's output in a background thread.

    ``exec_start(stream=True)`` blocks until the process exits, so chunks are
    accumulated into shared buffers. That lets the caller return the output
    collected before a timeout instead of discarding it — the reason
    ``asyncio.wait_for`` around a blocking call cannot implement a timeout on
    its own.
    """

    def __init__(self, api, exec_id):
        self._api = api
        self._exec_id = exec_id
        self._lock = threading.Lock()
        self._stdout = bytearray()
        self._stderr = bytearray()
        self.exit_code = -1
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            stream = self._api.exec_start(self._exec_id, stream=True, demux=True)
            for chunk_stdout, chunk_stderr in stream:
                with self._lock:
                    if chunk_stdout:
                        self._stdout += chunk_stdout
                    if chunk_stderr:
                        self._stderr += chunk_stderr
            inspect = self._api.exec_inspect(self._exec_id)
            exit_code = inspect.get("ExitCode")
            self.exit_code = -1 if exit_code is None else int(exit_code)
        except Exception as exc:  # re-raised by the caller on the non-timeout path
            self.error = exc

    def snapshot(self) -> tuple[str, str]:
        with self._lock:
            return (
                bytes(self._stdout).decode("utf-8", errors="replace"),
                bytes(self._stderr).decode("utf-8", errors="replace"),
            )


def _abandon_task(task: asyncio.Task) -> None:
    """Stop waiting on a background reader without leaking its eventual result."""
    def _consume(done: asyncio.Task) -> None:
        if not done.cancelled():
            done.exception()

    task.add_done_callback(_consume)
    task.cancel()


class DockerBackend(SandboxBackend):
    """Runs sandboxes as Docker containers on the local Docker daemon."""

    def __init__(self, network_name: str = "lucent-sandbox-net"):
        self._client: docker.DockerClient | None = None
        self._network_name = network_name
        self._allowlist_resolutions: dict[str, dict[str, list[str]]] = {}
        # Gateway addresses of the sandbox network, i.e. the host's own address
        # as seen from a sandbox. Populated when the network is created or
        # looked up; used to port-scope egress to the host in allowlist mode.
        self._network_gateway_ips: set[str] = set()

    def _workspace_volume_name(self, sandbox_id: str) -> str:
        """Return the named volume used to persist /workspace across rebuilds."""
        return f"lucent-sandbox-{sandbox_id}-workspace"

    def _docker(self) -> docker.DockerClient:
        if self._client is None:
            import os
            import subprocess

            base_url = os.environ.get("DOCKER_HOST")
            if not base_url:
                # Auto-detect: try docker context for Colima/Rancher/etc.
                try:
                    result = subprocess.run(
                        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        base_url = result.stdout.strip()
                except Exception:
                    logger.debug("Failed to inspect docker context", exc_info=True)

            if base_url:
                self._client = docker.DockerClient(base_url=base_url)
            else:
                self._client = docker.from_env()
        return self._client

    def _ensure_network(self, *, internal: bool = False) -> None:
        """Create the sandbox network if it doesn't exist.

        Args:
            internal: When True the network is isolated from the host (no
                external routing).  For ``allowlist`` mode this should be
                False — egress is controlled by iptables rules applied
                post-create, not by Docker's internal flag.

        If an existing network has a different ``internal`` setting, it will
        be recreated (disconnecting any containers on it first).
        """
        client = self._docker()
        try:
            existing = client.networks.get(self._network_name)
            # Remember the gateway: it is the host's address on this network and
            # therefore the destination whose ports the allowlist must scope.
            self._network_gateway_ips = self._gateway_ips_from_network(existing)
            # Check if the existing network matches the requested internal flag.
            # Docker stores this in attrs as "Internal" (capitalized).
            current_internal = bool(existing.attrs.get("Internal", False))
            if current_internal != internal:
                logger.warning(
                    "Sandbox network '%s' has internal=%s but internal=%s was requested; "
                    "recreating network to match",
                    self._network_name, current_internal, internal,
                )
                # Disconnect any attached containers before removing the network
                for container_info in existing.attrs.get("Containers", {}).keys():
                    try:
                        existing.disconnect(container_info, force=True)
                    except docker.errors.APIError:
                        pass
                try:
                    existing.remove()
                except docker.errors.APIError as exc:
                    logger.warning("Could not remove stale network %s: %s",
                                   self._network_name, exc)
                    return
                recreated = client.networks.create(
                    self._network_name, driver="bridge", internal=internal,
                )
                self._network_gateway_ips = self._gateway_ips_from_network(recreated)
                logger.info("Recreated sandbox network: %s (internal=%s)",
                            self._network_name, internal)
        except docker.errors.NotFound:
            created = client.networks.create(
                self._network_name, driver="bridge", internal=internal,
            )
            self._network_gateway_ips = self._gateway_ips_from_network(created)
            logger.info("Created sandbox network: %s (internal=%s)", self._network_name, internal)

    @staticmethod
    def _gateway_ips_from_network(network) -> set[str]:
        """Return the IPv4 gateway addresses configured on a Docker network."""
        attrs = getattr(network, "attrs", None) or {}
        ipam = attrs.get("IPAM") or {}
        gateways: set[str] = set()
        for config in ipam.get("Config") or []:
            gateway = (config or {}).get("Gateway")
            if gateway:
                gateways.add(str(gateway))
        return gateways

    def _effective_resource_limits(self, config: SandboxConfig) -> tuple[str | int, float]:
        """Return requested limits capped by the Docker host's advertised capacity."""
        memory_limit: str | int = config.memory_limit
        cpu_limit = config.cpu_limit
        try:
            host_info = self._docker().info()
        except Exception:
            logger.debug("Unable to inspect Docker host resource capacity", exc_info=True)
            return memory_limit, cpu_limit

        if not isinstance(host_info, dict):
            return memory_limit, cpu_limit

        host_cpus = host_info.get("NCPU")
        if isinstance(host_cpus, (int, float)) and not isinstance(host_cpus, bool):
            if host_cpus > 0 and cpu_limit > float(host_cpus):
                logger.warning(
                    "Sandbox CPU limit %.2f exceeds Docker host capacity %.2f; capping request",
                    cpu_limit,
                    float(host_cpus),
                )
                cpu_limit = float(host_cpus)

        requested_memory = _memory_limit_bytes(config.memory_limit)
        host_memory = host_info.get("MemTotal")
        if (
            requested_memory is not None
            and isinstance(host_memory, int)
            and not isinstance(host_memory, bool)
            and host_memory > 0
            and requested_memory > host_memory
        ):
            logger.warning(
                "Sandbox memory limit %s exceeds Docker host capacity %d bytes; capping request",
                config.memory_limit,
                host_memory,
            )
            memory_limit = host_memory

        return memory_limit, cpu_limit

    async def create(self, config: SandboxConfig) -> SandboxInfo:
        sandbox_id = str(uuid.uuid4())
        # Always suffix the caller-provided base name with a unique slice of the
        # sandbox UUID. This guarantees retries of the same task never collide
        # on the container name even if a previous attempt's container is still
        # in the middle of being cleaned up (or was leaked entirely). Without
        # this suffix, re-running a failed task hits a Docker 409 conflict.
        if config.name:
            name = f"{config.name}-{sandbox_id[:8]}"
        else:
            name = f"lucent-sandbox-{sandbox_id[:12]}"
        info = SandboxInfo(
            id=sandbox_id,
            name=name,
            status=SandboxStatus.CREATING,
            config=config,
            created_at=datetime.now(timezone.utc),
        )

        dc_config: DevcontainerConfig | None = None

        try:
            if config.network_mode == "allowlist":
                self._allowlist_resolutions[sandbox_id] = await self._resolve_allowlist_hosts(
                    sandbox_id, config,
                )
            container = await asyncio.to_thread(self._create_container, sandbox_id, name, config)
            info.container_id = container.id

            # Clone repo if configured
            if config.repo_url:
                # Ensure git is installed — many base images (python:*-slim, node:*-slim,
                # alpine, debian:*-slim) don't ship with it.
                install_git_result = await self.exec(
                    sandbox_id,
                    "command -v git >/dev/null 2>&1 || "
                    "( (command -v apt-get >/dev/null 2>&1 && apt-get update -qq && "
                    "apt-get install -y -qq git >/dev/null 2>&1) || "
                    "(command -v apk >/dev/null 2>&1 && apk add --no-cache git >/dev/null 2>&1) || "
                    "(command -v yum >/dev/null 2>&1 && yum install -y -q git >/dev/null 2>&1) )",
                    timeout=120,
                )
                if install_git_result.exit_code != 0:
                    raise RuntimeError(
                        "Git not available in sandbox image and auto-install failed. "
                        "Use an image with git pre-installed, or set setup_commands to install it."
                    )

                clone_env = None
                if config.git_credentials and config.repo_url.startswith("https://"):
                    await self._ensure_git_askpass_script(sandbox_id)
                    clone_env = self._build_git_auth_env(config.git_credentials)
                clone_result = await self.exec(
                    sandbox_id,
                    self._build_clone_command(config),
                    env=clone_env,
                    timeout=120,
                )
                if clone_result.exit_code != 0:
                    sanitized_stderr = self._sanitize_git_output(clone_result.stderr, config)
                    raise RuntimeError(f"Git clone failed: {sanitized_stderr}")

            # An empty managed-tool workspace cannot contain a devcontainer.
            if config.repo_url:
                dc_config = await self._detect_devcontainer(sandbox_id)
                if dc_config:
                    info.devcontainer = _devcontainer_to_dict(dc_config)

                    # Handle image override: rebuild with devcontainer image
                    if dc_config.image and dc_config.image != config.image:
                        info = await self._rebuild_with_image(
                            sandbox_id, name, config, dc_config.image, info
                        )

                    # Handle Dockerfile build
                    if dc_config.build_dockerfile:
                        await self._build_devcontainer_image(sandbox_id, config, dc_config)

                    # Run devcontainer lifecycle commands (before user setup)
                    for cmd in dc_config.all_setup_commands:
                        result = await self.exec(sandbox_id, cmd, timeout=300)
                        if result.exit_code != 0:
                            logger.warning(
                                "Devcontainer command failed in %s: %s (exit %d)",
                                name, cmd, result.exit_code,
                            )

            # Run user setup commands (after devcontainer commands)
            for cmd in config.setup_commands:
                result = await self.exec(sandbox_id, cmd, timeout=300)
                if result.exit_code != 0:
                    logger.warning(
                        "Setup command failed in %s: %s (exit %d)",
                        name,
                        cmd,
                        result.exit_code,
                    )
                    # Don't fail the sandbox — setup commands are best-effort

            # Start MCP bridge when task-scoped key is present
            if mcp_enabled(config):
                bridge_started = await self._start_mcp_bridge(sandbox_id, config)
                if not bridge_started:
                    raise RuntimeError("Failed to start sandbox MCP bridge")

            # Apply network allowlist after all setup is complete so clone and
            # package installation can proceed freely beforehand.
            if config.network_mode == "allowlist":
                try:
                    await self._apply_network_allowlist(
                        sandbox_id,
                        config,
                        allowed_ips=self._allowed_ips_for_sandbox(sandbox_id),
                    )
                except RuntimeError as exc:
                    raise RuntimeError(str(exc)) from exc

            info.status = SandboxStatus.READY
            info.ready_at = datetime.now(timezone.utc)
            logger.info("Sandbox ready: %s (%s)", name, sandbox_id[:12])

            # Run postStartCommand after sandbox is READY
            if dc_config and dc_config.post_start_command:
                for cmd in dc_config.post_start_command:
                    result = await self.exec(sandbox_id, cmd, timeout=300)
                    if result.exit_code != 0:
                        logger.warning(
                            "Devcontainer postStart failed in %s: %s (exit %d)",
                            name, cmd, result.exit_code,
                        )

        except Exception as e:
            info.status = SandboxStatus.FAILED
            info.error = str(e)
            logger.error("Failed to create sandbox %s: %s", name, e)

        # If we left CREATING but never reached READY, the container (if any)
        # is a failed partial sandbox — destroy it so orphan containers don't
        # pile up and block retries on the same name. This runs regardless of
        # whether we hit an exception or returned early with FAILED status.
        if info.status != SandboxStatus.READY and info.container_id:
            try:
                await self._remove_bridge(sandbox_id)
                await asyncio.to_thread(self._force_remove_container, info.container_id)
            except Exception as cleanup_err:
                logger.warning(
                    "Failed to clean up partial sandbox container %s: %s",
                    info.container_id[:12], cleanup_err,
                )

        return info

    async def _detect_devcontainer(
        self, sandbox_id: str, working_dir: str = "/workspace",
    ) -> DevcontainerConfig | None:
        """Detect devcontainer.json inside the sandbox."""
        async def exec_fn(command: str, cwd: str | None) -> tuple[int, str, str]:
            result = await self.exec(sandbox_id, command, cwd=cwd or working_dir, timeout=30)
            return result.exit_code, result.stdout, result.stderr
        return await detect_devcontainer(exec_fn, working_dir)

    async def _rebuild_with_image(
        self,
        sandbox_id: str,
        name: str,
        config: SandboxConfig,
        image: str,
        info: SandboxInfo,
    ) -> SandboxInfo:
        """Rebuild the sandbox with a different container image."""
        logger.info("Rebuilding sandbox %s with devcontainer image: %s", name, image)
        try:
            # Stop and remove current container
            container = self._find_container(sandbox_id)
            await self._remove_bridge(sandbox_id)
            if container:
                await asyncio.to_thread(container.stop, timeout=10)
                await asyncio.to_thread(container.remove, force=True)

            # Create new container with devcontainer image
            new_config = SandboxConfig(
                image=image,
                name=config.name,
                repo_url=config.repo_url,
                branch=config.branch,
                setup_commands=config.setup_commands,
                env_vars=config.env_vars,
                working_dir=config.working_dir,
                docker_bind_mounts=config.docker_bind_mounts,
                memory_limit=config.memory_limit,
                cpu_limit=config.cpu_limit,
                disk_limit=config.disk_limit,
                network_mode=config.network_mode,
                allowed_hosts=config.allowed_hosts,
                extra_hosts=config.extra_hosts,
                timeout_seconds=config.timeout_seconds,
                idle_timeout_seconds=config.idle_timeout_seconds,
                mcp_bridge_port=config.mcp_bridge_port,
                git_credentials=config.git_credentials,
                git_credentials_ttl=config.git_credentials_ttl,
                task_id=config.task_id,
                request_id=config.request_id,
                organization_id=config.organization_id,
                requesting_user_id=config.requesting_user_id,
            )
            new_container = await asyncio.to_thread(
                self._create_container, sandbox_id, name, new_config,
            )
            info.container_id = new_container.id
            info.status = SandboxStatus.CREATING
        except Exception as e:
            logger.error("Failed to rebuild sandbox %s with image %s: %s", name, image, e)
        return info

    async def _build_devcontainer_image(
        self,
        sandbox_id: str,
        config: SandboxConfig,
        dc_config: DevcontainerConfig,
    ) -> str | None:
        """Build a Docker image from a devcontainer Dockerfile. Returns image tag or None."""
        logger.info(
            "Building devcontainer image from %s for sandbox %s",
            dc_config.build_dockerfile, sandbox_id[:12],
        )
        # Delegate to docker build inside the container
        context = dc_config.build_context or "."
        dockerfile = dc_config.build_dockerfile
        image_tag = f"lucent-dc-{sandbox_id[:12]}"
        build_cmd = (
            f"docker build -f {shlex.quote(dockerfile)} "
            f"-t {shlex.quote(image_tag)} {shlex.quote(context)}"
        )
        result = await self.exec(sandbox_id, build_cmd, cwd="/workspace", timeout=600)
        if result.exit_code != 0:
            logger.warning("Devcontainer Dockerfile build failed: %s", result.stderr[:200])
            return None
        return f"lucent-dc-{sandbox_id[:12]}"

    def _create_container(
        self, sandbox_id: str, name: str, config: SandboxConfig
    ) -> docker.models.containers.Container:
        client = self._docker()
        memory_limit, cpu_limit = self._effective_resource_limits(config)

        # Pull image if needed
        try:
            client.images.get(config.image)
        except docker.errors.ImageNotFound:
            logger.info("Pulling image: %s", config.image)
            client.images.pull(config.image)

        labels = {
            f"{LABEL_PREFIX}.id": sandbox_id,
            f"{LABEL_PREFIX}.managed": "true",
        }
        if config.task_id:
            labels[f"{LABEL_PREFIX}.task-id"] = config.task_id
        if config.request_id:
            labels[f"{LABEL_PREFIX}.request-id"] = config.request_id

        # Network configuration
        network_mode = None
        networking_config = None
        cap_add = []
        dns: list[str] = []
        extra_hosts = dict(config.extra_hosts)
        if config.network_mode == "none":
            network_mode = "none"
        elif config.network_mode in ("bridge", "allowlist"):
            # Use internal=False for both modes: for allowlist, iptables rules
            # (applied post-create) control egress rather than Docker's internal
            # flag, which would block DNS resolution during the setup phase.
            self._ensure_network(internal=False)
            networking_config = client.api.create_networking_config(
                {self._network_name: client.api.create_endpoint_config()}
            )
            # Explicit DNS servers so the custom bridge network resolves external
            # hostnames correctly on Docker Desktop and Colima.
            dns = ["8.8.8.8", "1.1.1.1"]
            if config.network_mode == "allowlist":
                # NET_ADMIN needed to apply iptables rules post-create
                cap_add = ["NET_ADMIN"]
                # Pin DNS to the addresses approved by the trusted backend.
                # This prevents CDN DNS rotation inside the container from
                # resolving a destination that the egress policy cannot allow.
                extra_hosts.update({
                    host: addresses[0]
                    for host, addresses in self._allowlist_resolutions.get(sandbox_id, {}).items()
                    if self._validate_iptables_destination(host) is None and addresses
                })
        # For "allowlist" mode, we use bridge + iptables (handled post-create)

        # Disk quota via storage driver (overlay2 with quota support, btrfs, zfs).
        # Falls back gracefully when the storage driver does not support it.
        storage_opt: dict[str, str] | None = None
        if config.disk_limit:
            storage_opt = {"size": config.disk_limit}

        workspace_volume = self._workspace_volume_name(sandbox_id)
        volumes: dict[str, dict[str, str]] = {
            workspace_volume: {"bind": "/workspace", "mode": "rw"}
        }
        for mount in config.docker_bind_mounts:
            source = str(mount.get("source", "")).strip()
            target = str(mount.get("target", "")).strip()
            if not source or not target.startswith("/"):
                raise ValueError("Docker bind mounts require a source and absolute target path")
            if target == "/workspace" or target.startswith("/workspace/"):
                raise ValueError("Docker bind mounts cannot replace the managed /workspace volume")
            volumes[source] = {
                "bind": target,
                "mode": "ro" if mount.get("read_only", False) else "rw",
            }
        container_kwargs: dict = dict(
            image=config.image,
            name=name,
            labels=labels,
            detach=True,
            stdin_open=True,
            tty=False,
            working_dir=config.working_dir,
            environment=primary_env(config),
            mem_limit=memory_limit,
            nano_cpus=int(cpu_limit * 1e9),
            network_mode=network_mode,
            # Docker SDK 7.x requires network= alongside networking_config=
            network=self._network_name if networking_config is not None else None,
            networking_config=networking_config,
            dns=dns or None,
            extra_hosts=extra_hosts or None,
            cap_add=cap_add or None,
            security_opt=["no-new-privileges"],
            read_only=False,  # Repos need write access
            volumes=volumes,
            # Docker's default tmpfs options include `noexec`, which breaks
            # scripts we stage to /tmp (notably the git askpass helper used
            # for authenticated repo clones). Explicitly allow exec here.
            tmpfs={"/tmp": "size=512m,exec"},
            stop_signal="SIGTERM",
            auto_remove=False,
        )
        if storage_opt:
            try:
                container_kwargs["storage_opt"] = storage_opt
                container = client.containers.run(**container_kwargs)
                return container
            except docker.errors.APIError as exc:
                if "storage opt" in str(exc).lower() or "quota" in str(exc).lower():
                    logger.warning(
                        "Storage quota not supported by Docker storage driver (%s); "
                        "creating container without disk limit",
                        exc,
                    )
                    del container_kwargs["storage_opt"]
                else:
                    raise

        try:
            container = client.containers.run(**container_kwargs)
            return container
        except docker.errors.APIError as exc:
            # Name conflict from a stale/orphan container (e.g. from a previous
            # failed attempt). Force-remove and retry once.
            if exc.status_code == 409 and "already in use" in str(exc).lower():
                logger.warning(
                    "Container name '%s' already exists; removing orphan and retrying",
                    name,
                )
                try:
                    stale = client.containers.get(name)
                    stale.remove(force=True)
                except docker.errors.NotFound:
                    pass
                container = client.containers.run(**container_kwargs)
                return container
            raise

    async def _start_mcp_bridge(
        self, sandbox_id: str, config: SandboxConfig
    ) -> bool:
        """Start a trusted bridge sidecar in the user container's network."""
        container = self._find_container(sandbox_id)
        if container is None:
            logger.error("Cannot start MCP bridge for missing sandbox %s", sandbox_id[:12])
            return False

        port = bridge_port(config)
        bridge_id = str(uuid.uuid4())
        client = self._docker()
        image = bridge_image()
        try:
            await asyncio.to_thread(self._pull_image_if_missing, image)
            bridge_container = await asyncio.to_thread(
                client.containers.run,
                image=image,
                command=bridge_command(),
                name=f"lucent-sandbox-bridge-{bridge_id[:12]}",
                labels={
                    f"{LABEL_PREFIX}.managed": "false",
                    f"{LABEL_PREFIX}.bridge-id": bridge_id,
                    f"{LABEL_PREFIX}.sandbox-id": sandbox_id,
                },
                detach=True,
                stdin_open=False,
                tty=False,
                environment=bridge_env(config),
                network_mode=f"container:{container.id}",
                mem_limit="128m",
                nano_cpus=int(0.25 * 1e9),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                read_only=True,
                tmpfs={"/tmp": "size=16m,noexec,nosuid"},
                restart_policy={"Name": "unless-stopped"},
                auto_remove=False,
            )
        except Exception as exc:
            logger.error(
                "Failed to start MCP bridge sidecar for sandbox %s: %s",
                sandbox_id[:12], exc,
            )
            return False

        health_command = [
            "python3",
            "-c",
            (
                "import urllib.request,sys;"
                "resp=urllib.request.urlopen("
                f"'http://127.0.0.1:{port}/health',timeout=5);"
                "sys.exit(0 if resp.status==200 else 1)"
            ),
        ]
        try:
            for _ in range(10):
                await asyncio.sleep(1)
                probe = await asyncio.to_thread(
                    bridge_container.exec_run, health_command, demux=True
                )
                if probe[0] == 0:
                    logger.info(
                        "Sandbox MCP bridge started on 127.0.0.1:%d (%s)",
                        port, sandbox_id[:12],
                    )
                    return True
                bridge_container.reload()
                if bridge_container.status != "running":
                    break
        except Exception:
            logger.warning(
                "MCP bridge sidecar probe failed for sandbox %s",
                sandbox_id[:12], exc_info=True,
            )
        logger.error("Sandbox MCP bridge health check failed for %s", sandbox_id[:12])
        await self._remove_bridge(sandbox_id)
        return False

    def _pull_image_if_missing(self, image: str) -> None:
        client = self._docker()
        try:
            client.images.get(image)
        except docker.errors.ImageNotFound:
            logger.info("Pulling sandbox MCP bridge image: %s", image)
            client.images.pull(image)

    def _find_bridge(
        self, sandbox_id: str
    ) -> docker.models.containers.Container | None:
        client = self._docker()
        containers = client.containers.list(
            all=True,
            filters={
                "label": [
                    f"{LABEL_PREFIX}.bridge-id",
                    f"{LABEL_PREFIX}.sandbox-id={sandbox_id}",
                ]
            },
        )
        return containers[0] if containers else None

    async def rebind_bridge(self, sandbox_id: str, config: SandboxConfig) -> bool:
        """Replace the bridge sidecar so it serves ``config``'s task.

        The old sidecar is always removed; a new one starts only when the config
        carries a task, mirroring ``create()``.
        """
        await self._remove_bridge(sandbox_id)
        if not mcp_enabled(config):
            return True
        return await self._start_mcp_bridge(sandbox_id, config)

    async def _remove_bridge(self, sandbox_id: str) -> None:
        bridge = self._find_bridge(sandbox_id)
        if bridge is None:
            return
        try:
            await asyncio.to_thread(bridge.remove, force=True)
            logger.info("Removed sandbox MCP bridge sidecar: %s", sandbox_id[:12])
        except docker.errors.NotFound:
            pass
        except Exception:
            logger.warning(
                "Failed to remove sandbox MCP bridge sidecar %s",
                sandbox_id[:12], exc_info=True,
            )

    async def _apply_network_allowlist(
        self,
        sandbox_id: str,
        config: SandboxConfig,
        *,
        allowed_ips: list[str] | None = None,
    ) -> None:
        """Apply iptables egress rules inside the container for allowlist mode.

        Resolves each entry in ``config.allowed_hosts`` to an IP address, then
        installs OUTPUT chain rules that allow only those destinations (plus
        loopback and already-established flows) and drop everything else.

        Requires the container to have the NET_ADMIN capability and iptables
        available in the image. iptables is probed explicitly before the rules
        run: a stock image without it fails with a message naming the image,
        the requested mode, and the allowed hosts. Silently downgrading
        allowlist to bridge would defeat the whole point of the security
        boundary, so any failure raises.

        Raises:
            RuntimeError: If iptables is unavailable or any rule fails. The
                caller must mark the sandbox as failed.
        """
        # Resolve allowed hosts before the policy is installed. This avoids one
        # Docker exec per host while keeping address validation in the trusted
        # backend process.
        if allowed_ips is None:
            host_resolutions = await self._resolve_allowlist_hosts(sandbox_id, config)
            allowed_ips = [
                address
                for addresses in host_resolutions.values()
                for address in addresses
            ]

        # De-duplicate while preserving order (handles literal + resolved overlap)
        seen: set[str] = set()
        unique_ips = [ip for ip in allowed_ips if not (ip in seen or seen.add(ip))]

        rules: list[str] = [
            "iptables -F OUTPUT",
            "iptables -A OUTPUT -o lo -j ACCEPT",
            "iptables -A OUTPUT -m state --state ESTABLISHED,RELATED -j ACCEPT",
            # Allow DNS to the container's own resolver (Docker injects 127.0.0.11
            # as a stub resolver on bridge networks). Without this, name lookups
            # inside the sandbox break the moment the policy switches to DROP.
            "iptables -A OUTPUT -p udp --dport 53 -j ACCEPT",
            "iptables -A OUTPUT -p tcp --dport 53 -j ACCEPT",
        ]
        host_gateway_ips = set(self._network_gateway_ips)
        for ip in unique_ips:
            if ip in host_gateway_ips:
                # This destination is the Docker host itself. Accepting the
                # whole destination would expose every service published on
                # the host (Postgres 5433, Ollama 11434, ...), so allow only
                # the ports a sandbox legitimately needs.
                for port in _HOST_GATEWAY_ALLOWED_PORTS:
                    rules.append(
                        f"iptables -A OUTPUT -d {shlex.quote(ip)} "
                        f"-p tcp --dport {port} -j ACCEPT"
                    )
            else:
                rules.append(f"iptables -A OUTPUT -d {shlex.quote(ip)} -j ACCEPT")
        rules.append("iptables -P OUTPUT DROP")

        # Probe the capability explicitly. Previously this lived only inside
        # the ``set -eu`` script below: a missing iptables made `command -v`
        # return non-zero with no stderr, so the caller interpolated an empty
        # reason ("failed: .") and the real cause — no iptables in the image —
        # was invisible. The probe makes the cause part of the message.
        probe = await self.exec(
            sandbox_id, "command -v iptables", timeout=10, user="root",
        )
        if probe.exit_code != 0:
            raise RuntimeError(
                allowlist_enforcement_error(
                    config.image,
                    config.network_mode,
                    list(config.allowed_hosts),
                )
            )

        policy = "\n".join([
            "set -eu",
            "command -v iptables >/dev/null",
            *rules,
        ])
        res = await self.exec(sandbox_id, policy, timeout=10, user="root")
        if res.exit_code != 0:
            detail = res.stderr.strip()
            if not detail:
                detail = (
                    f"iptables exited {res.exit_code} while applying the policy "
                    "and wrote no stderr"
                )
            raise RuntimeError(
                f"Network allowlist policy failed for image {config.image!r} "
                f"(network_mode={config.network_mode!r}, "
                f"allowed_hosts={list(config.allowed_hosts)!r}): {detail}. "
                "Sandbox security policy could not be applied."
            )

        scoped_gateways = sorted(set(unique_ips) & host_gateway_ips)
        logger.info(
            "Applied network allowlist in sandbox %s (%d allowed IPs from %d hosts"
            "%s)",
            sandbox_id[:12], len(unique_ips), len(config.allowed_hosts),
            (
                f"; host gateway {', '.join(scoped_gateways)} restricted to "
                f"ports {list(_HOST_GATEWAY_ALLOWED_PORTS)}"
            ) if scoped_gateways else "",
        )

    async def _resolve_allowlist_hosts(
        self, sandbox_id: str, config: SandboxConfig,
    ) -> dict[str, list[str]]:
        """Resolve every allowed host once in the trusted backend process."""
        resolutions: dict[str, list[str]] = {}
        unresolved: list[str] = []
        for host in config.allowed_hosts:
            literal_ip = self._validate_iptables_destination(host)
            if literal_ip is not None:
                resolutions[host] = [literal_ip]
                continue

            addresses = await self._resolve_ipv4_addresses(host)
            if addresses:
                resolutions[host] = addresses
            else:
                unresolved.append(host)
                logger.warning(
                    "Allowlist: no IPv4 addresses found for host %r in sandbox %s",
                    host, sandbox_id[:12],
                )

        if not resolutions:
            raise RuntimeError(
                f"Network allowlist requested but no allowed_hosts could be resolved "
                f"to IPv4 addresses (unresolved: {unresolved}). Refusing to apply "
                f"a no-op allowlist that would leave egress wide open."
            )
        return resolutions

    def _allowed_ips_for_sandbox(self, sandbox_id: str) -> list[str]:
        """Return the pre-container addresses used for DNS pinning and egress rules."""
        return [
            address
            for addresses in self._allowlist_resolutions.get(sandbox_id, {}).values()
            for address in addresses
        ]

    async def _resolve_ipv4_addresses(self, host: str) -> list[str]:
        """Resolve and validate IPv4 addresses for an allowlisted host."""
        try:
            records = await asyncio.to_thread(socket.getaddrinfo, host, None, socket.AF_INET)
        except OSError:
            return []

        addresses: list[str] = []
        for record in records:
            address = self._validate_iptables_destination(record[4][0])
            if address:
                addresses.append(address)
        return list(dict.fromkeys(addresses))

    def _build_clone_command(self, config: SandboxConfig) -> str:
        url = self._sanitize_repo_url(config.repo_url)
        parts: list[str] = ["git", "clone", "--depth=1"]
        if config.branch:
            parts.extend(["-b", config.branch])
        if url:
            parts.append(url)
        # Clone directly into working_dir (which starts empty)
        parts.append(".")
        return " ".join(shlex.quote(part) for part in parts)

    async def _ensure_git_askpass_script(self, sandbox_id: str) -> None:
        script = (
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  *Username*) printf "%s\\n" "${LUCENT_GIT_USERNAME:-x-access-token}" ;;\n'
            '  *Password*) printf "%s\\n" "${LUCENT_GIT_TOKEN:-}" ;;\n'
            '  *) printf "\\n" ;;\n'
            "esac\n"
        )
        await self._write_file_unchecked(sandbox_id, _GIT_ASKPASS_PATH, script.encode("utf-8"))
        await self.exec(sandbox_id, f"chmod 700 {shlex.quote(_GIT_ASKPASS_PATH)}", timeout=10)

    @staticmethod
    def _parse_git_credentials(credentials: str) -> tuple[str, str]:
        if ":" in credentials:
            username, password = credentials.split(":", 1)
            if username and password:
                return username, password
        return "x-access-token", credentials

    def _build_git_auth_env(self, credentials: str) -> dict[str, str]:
        username, token = self._parse_git_credentials(credentials)
        return {
            "GIT_ASKPASS": _GIT_ASKPASS_PATH,
            "GIT_TERMINAL_PROMPT": "0",
            "LUCENT_GIT_USERNAME": username,
            "LUCENT_GIT_TOKEN": token,
        }

    @staticmethod
    def _sanitize_repo_url(repo_url: str | None) -> str | None:
        if not repo_url:
            return repo_url
        try:
            parsed = urlsplit(repo_url)
            if not parsed.scheme or not parsed.netloc or "@" not in parsed.netloc:
                return repo_url
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))
        except Exception:
            return repo_url

    def _sanitize_git_output(self, text: str, config: SandboxConfig) -> str:
        sanitized = text
        if config.git_credentials:
            sanitized = sanitized.replace(config.git_credentials, "***")
            _, token = self._parse_git_credentials(config.git_credentials)
            sanitized = sanitized.replace(token, "***")
        if config.repo_url:
            clean_url = self._sanitize_repo_url(config.repo_url)
            if clean_url and clean_url != config.repo_url:
                sanitized = sanitized.replace(config.repo_url, clean_url)
        return sanitized

    async def exec(
        self,
        sandbox_id: str,
        command: str | list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: int = 300,
        user: str | None = None,
    ) -> ExecResult:
        container = self._find_container(sandbox_id)
        if container is None:
            return ExecResult(exit_code=-1, stdout="", stderr="Sandbox not found", timed_out=False)

        api = container.client.api
        pidfile = f"{_EXEC_PIDFILE_PREFIX}{uuid.uuid4().hex}.pid"
        wrapped = _wrap_exec_command(command, pidfile)

        start = time.monotonic()
        exec_id = await asyncio.to_thread(
            self._exec_create, api, container, wrapped, cwd, env, user
        )
        stream = _ExecStream(api, exec_id)
        reader = asyncio.create_task(asyncio.to_thread(stream.run))

        # A deadline the caller can actually rely on: the exec runs in a
        # worker thread, so timing out the await alone would leave the process
        # running in the container. On expiry we kill the process group and
        # drain whatever output was produced. The reader is shielded so it
        # survives the first timeout and can be awaited again after the kill.
        try:
            await asyncio.wait_for(asyncio.shield(reader), timeout=timeout)
        except TimeoutError:
            await asyncio.to_thread(
                self._terminate_exec, api, container, exec_id, pidfile, user
            )
            try:
                await asyncio.wait_for(
                    asyncio.shield(reader), timeout=_EXEC_DRAIN_GRACE_SECONDS
                )
            except TimeoutError:
                _abandon_task(reader)
            except Exception:
                pass  # The partial output is what the timeout path reports.
            stdout, stderr = stream.snapshot()
            return ExecResult(
                exit_code=-1,
                stdout=stdout,
                stderr=_timeout_stderr(stderr, timeout),
                duration_ms=int((time.monotonic() - start) * 1000),
                timed_out=True,
            )

        await reader
        if stream.error is not None:
            raise stream.error
        stdout, stderr = stream.snapshot()
        return ExecResult(
            exit_code=stream.exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int((time.monotonic() - start) * 1000),
            timed_out=False,
        )

    @staticmethod
    def _exec_create(
        api,
        container: docker.models.containers.Container,
        cmd: list[str],
        cwd: str | None,
        env: dict[str, str] | None,
        user: str | None,
    ) -> str:
        created = api.exec_create(
            container.id,
            cmd,
            workdir=cwd,
            environment=env,
            user=user,
            stdout=True,
            stderr=True,
        )
        return created["Id"]

    def _terminate_exec(
        self,
        api,
        container: docker.models.containers.Container,
        exec_id: str,
        pidfile: str,
        user: str | None,
    ) -> None:
        """Kill a timed-out exec's process group inside the container."""
        try:
            inspect = api.exec_inspect(exec_id)
        except Exception:
            inspect = None
        if inspect and not inspect.get("Running", True):
            return  # Exited between the deadline and the kill — nothing to do.

        pid = self._read_exec_pid(api, container, pidfile, user)
        if pid is None:
            logger.warning(
                "Unable to determine pid of timed-out exec %s; process may still run",
                str(exec_id)[:12],
            )
            return

        # The exec process leads its own process group, so a negative pid
        # signals the shell and every descendant it spawned. SIGKILL skips the
        # wrapper's EXIT trap, so the pidfile is removed here instead.
        script = (
            f"kill -KILL -{pid} 2>/dev/null || true; "
            f"kill -KILL {pid} 2>/dev/null || true; "
            f"rm -f {shlex.quote(pidfile)} 2>/dev/null || true"
        )
        try:
            kill_exec = api.exec_create(container.id, ["sh", "-c", script], user=user)
            api.exec_start(kill_exec["Id"], demux=True)
            logger.info(
                "Killed timed-out exec %s (pid %d)", str(exec_id)[:12], pid,
            )
        except Exception:
            logger.warning(
                "Failed to kill timed-out exec %s", str(exec_id)[:12], exc_info=True,
            )

    @staticmethod
    def _read_exec_pid(
        api,
        container: docker.models.containers.Container,
        pidfile: str,
        user: str | None,
    ) -> int | None:
        """Read the container-namespace pid published by the exec wrapper."""
        deadline = time.monotonic() + _EXEC_PIDFILE_WAIT_SECONDS
        while True:
            try:
                reader = api.exec_create(
                    container.id,
                    ["sh", "-c", f"cat {shlex.quote(pidfile)} 2>/dev/null || true"],
                    user=user,
                )
                raw = api.exec_start(reader["Id"])
            except Exception:
                logger.debug("Failed to read exec pidfile %s", pidfile, exc_info=True)
                return None
            text = (raw or b"").decode("ascii", "ignore").strip()
            # Pid 1 belongs to the container init, never to an exec.
            if text.isdigit() and int(text) > 1:
                return int(text)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        container = self._find_container(sandbox_id)
        if container is None:
            raise FileNotFoundError(f"Sandbox {sandbox_id} not found")

        result = await self.exec(sandbox_id, f"cat {shlex.quote(path)}", timeout=10)
        if result.exit_code != 0:
            raise FileNotFoundError(f"File not found: {path}")
        return result.stdout.encode("utf-8")

    async def write_file(self, sandbox_id: str, path: str, content: bytes) -> None:
        """Write a file into the sandbox. Path must be inside the workspace root.

        For internal/trusted paths outside the workspace (e.g., the MCP bridge
        installed at /tmp), use ``_write_file_unchecked`` instead.
        """
        safe_path = self._validate_workspace_path(path)
        await self._write_file_unchecked(sandbox_id, safe_path, content)

    async def _write_file_unchecked(self, sandbox_id: str, path: str, content: bytes) -> None:
        """Write a file into the sandbox without workspace-path validation.

        Only call this for paths the caller has already validated (e.g., hard-coded
        internal paths like /tmp/lucent_mcp_bridge.py).

        Uses base64-encoded stdin via exec rather than Docker's put_archive API —
        put_archive has been observed to silently fail for /tmp on some Docker
        Desktop backends (returns truthy but the file doesn't land).
        """
        import base64

        abs_path = path if path.startswith("/") else f"/{path}"
        parent_dir = os.path.dirname(abs_path) or "/"

        # Ensure parent dir exists, then write via base64 pipe.
        encoded = base64.b64encode(content).decode("ascii")
        cmd = (
            f"mkdir -p {shlex.quote(parent_dir)} && "
            f"printf '%s' {shlex.quote(encoded)} | base64 -d > {shlex.quote(abs_path)}"
        )
        result = await self.exec(sandbox_id, cmd, timeout=30)
        if result.exit_code != 0:
            logger.error(
                "Failed to write file %s in sandbox %s: %s",
                abs_path, sandbox_id[:12], result.stderr[:200],
            )
            raise RuntimeError(f"File write failed for {path}: {result.stderr[:200]}")

    @staticmethod
    def _validate_iptables_destination(value: str) -> str | None:
        """Validate IPv4 destination used in iptables commands."""
        value = value.strip()
        if not value:
            return None
        try:
            addr = ipaddress.ip_address(value)
            if isinstance(addr, ipaddress.IPv4Address):
                return str(addr)
            logger.warning("Allowlist: IPv6 destination %r is not supported by iptables", value)
            return None
        except ValueError:
            pass
        try:
            net = ipaddress.ip_network(value, strict=False)
            if isinstance(net, ipaddress.IPv4Network):
                return str(net)
            logger.warning("Allowlist: IPv6 network %r is not supported by iptables", value)
            return None
        except ValueError:
            return None

    @staticmethod
    def _validate_workspace_path(path: str, workspace_root: str = "/workspace") -> str:
        """Resolve and validate path is contained inside workspace_root."""
        if not path:
            raise ValueError("Path must not be empty")

        normalized = os.path.normpath(path)
        if os.path.isabs(normalized):
            candidate = normalized
        else:
            candidate = os.path.join(workspace_root, normalized)
        resolved_candidate = os.path.realpath(candidate)
        resolved_root = os.path.realpath(workspace_root)
        root_prefix = resolved_root.rstrip("/") + "/"
        if resolved_candidate != resolved_root and not resolved_candidate.startswith(root_prefix):
            raise ValueError(f"Path escapes workspace root: {path}")
        return resolved_candidate

    async def list_files(self, sandbox_id: str, path: str = "/workspace") -> list[dict]:
        result = await self.exec(
            sandbox_id,
            f"find {shlex.quote(path)} -maxdepth 1 -printf '%T@ %s %y %p\\n' 2>/dev/null || "
            f"ls -la {shlex.quote(path)} 2>/dev/null",
            timeout=10,
        )
        files = []
        for line in result.stdout.strip().splitlines():
            parts = line.split(None, 3)
            if len(parts) >= 4:
                files.append(
                    {
                        "path": parts[3],
                        "size": int(parts[1]) if parts[1].isdigit() else 0,
                        "is_dir": parts[2] == "d",
                    }
                )
        return files

    async def get(self, sandbox_id: str) -> SandboxInfo | None:
        container = self._find_container(sandbox_id)
        if container is None:
            return None

        container.reload()
        status_map = {
            "created": SandboxStatus.CREATING,
            "running": SandboxStatus.READY,
            "paused": SandboxStatus.STOPPED,
            "exited": SandboxStatus.STOPPED,
            "dead": SandboxStatus.FAILED,
        }
        status = status_map.get(container.status, SandboxStatus.FAILED)

        return SandboxInfo(
            id=sandbox_id,
            name=container.name,
            status=status,
            config=SandboxConfig(),  # Config not stored on container; caller tracks it
            container_id=container.id,
        )

    async def stop(self, sandbox_id: str) -> None:
        container = self._find_container(sandbox_id)
        if container:
            await asyncio.to_thread(container.stop, timeout=10)
            logger.info("Stopped sandbox: %s", sandbox_id[:12])
        await self._remove_bridge(sandbox_id)

    async def destroy(self, sandbox_id: str) -> None:
        try:
            await self._remove_bridge(sandbox_id)
            container = self._find_container(sandbox_id)
            if container:
                try:
                    await asyncio.to_thread(container.stop, timeout=5)
                except Exception:
                    logger.debug(
                        "Failed to stop container %s before removal",
                        sandbox_id[:12],
                        exc_info=True,
                    )
                await asyncio.to_thread(container.remove, force=True)
                logger.info("Destroyed sandbox: %s", sandbox_id[:12])

            # Remove the named workspace volume so data doesn't persist indefinitely
            volume_name = self._workspace_volume_name(sandbox_id)
            try:
                client = self._docker()
                volume = await asyncio.to_thread(client.volumes.get, volume_name)
                await asyncio.to_thread(volume.remove)
                logger.info("Removed workspace volume: %s", volume_name)
            except docker.errors.NotFound:
                pass
            except Exception:
                logger.debug("Failed to remove workspace volume %s", volume_name, exc_info=True)
        finally:
            self._allowlist_resolutions.pop(sandbox_id, None)

    async def list_all(self) -> list[SandboxInfo]:
        client = self._docker()
        containers = await asyncio.to_thread(
            client.containers.list,
            all=True,
            filters={"label": f"{LABEL_PREFIX}.managed=true"},
        )
        results = []
        for c in containers:
            sid = c.labels.get(f"{LABEL_PREFIX}.id", c.id)
            status_map = {
                "created": SandboxStatus.CREATING,
                "running": SandboxStatus.READY,
                "paused": SandboxStatus.STOPPED,
                "exited": SandboxStatus.STOPPED,
                "dead": SandboxStatus.FAILED,
            }
            created_at = None
            raw_created = (getattr(c, "attrs", None) or {}).get("Created")
            if isinstance(raw_created, str):
                try:
                    created_at = datetime.fromisoformat(
                        raw_created.replace("Z", "+00:00")
                    )
                except ValueError:
                    logger.debug(
                        "Unparseable Docker creation time for %s: %r",
                        sid[:12],
                        raw_created,
                    )
            results.append(
                SandboxInfo(
                    id=sid,
                    name=c.name,
                    status=status_map.get(c.status, SandboxStatus.FAILED),
                    config=SandboxConfig(),
                    container_id=c.id,
                    created_at=created_at,
                )
            )
        return results

    def _find_container(self, sandbox_id: str) -> docker.models.containers.Container | None:
        client = self._docker()
        containers = client.containers.list(
            all=True,
            filters={"label": f"{LABEL_PREFIX}.id={sandbox_id}"},
        )
        return containers[0] if containers else None

    def _force_remove_container(self, container_id: str) -> None:
        """Force-remove a container by ID, ignoring NotFound.

        Used to clean up partial sandboxes when creation fails — leaving them
        behind causes name conflicts on retry and wastes resources.
        """
        client = self._docker()
        try:
            container = client.containers.get(container_id)
        except docker.errors.NotFound:
            return
        try:
            container.remove(force=True)
        except docker.errors.NotFound:
            pass
