# Sandboxes

Sandboxes are isolated execution environments for running code, installing dependencies, and performing tasks without affecting the host system. They run on a configurable backend — Docker containers, Kubernetes pods, or Azure Container Instances (ACI) container groups — managed by Lucent's sandbox API.

## Backends

`LUCENT_SANDBOX_BACKEND` selects the backend (`docker`, `kubernetes`, or
`aci`); unknown values fail closed rather than falling back to Docker. The API
is the same across backends, but isolation, resource enforcement, and lifecycle
behaviour differ:

- **Docker** — one container per sandbox on the local Docker daemon (plus an
  MCP-bridge sidecar container sharing its network namespace).
- **Kubernetes** — one pod per sandbox, with the bridge as a sidecar container.
  Isolated/allowlisted egress needs a CNI plugin that enforces NetworkPolicy.
- **ACI** — one container group per sandbox, with the user image and the bridge
  sidecar sharing a network namespace. The group is deployed privately into a
  delegated VNet subnet with no public IP. ACI support is implemented but has
  **not been verified against a live Azure subscription**; see
  [Azure Deployment Design](azure-deployment-design.md) §4.7 for the unverified
  areas and residual risks.

On ACI the sandbox image **must** ship a non-root `USER`: standard container
groups reject `runAsUser`, capabilities, and seccomp, so Lucent can only set
`privileged: false` and the image provides the rest
(`sandbox-images/Dockerfile.base` does).

## Overview

When Lucent needs to execute code — whether dispatched by a daemon task, a schedule, or a user request — it creates a sandbox. Each sandbox is:

- **Isolated**: Runs in its own container, pod, or container group with configurable resource limits
- **Ephemeral**: Created on demand and destroyed after use
- **Configurable**: Custom images, environment variables, network access, and setup commands
- **Devcontainer-aware**: Automatically detects and applies `.devcontainer/devcontainer.json` configs from cloned repositories

## Creating a Sandbox

### Via API

```bash
curl -X POST http://localhost:8766/api/sandboxes \
  -H "Authorization: Bearer hs_your_key" \
  -H "Content-Type: application/json" \
  -d '{
    "image": "python:3.12-slim",
    "repo_url": "https://github.com/your-org/your-repo",
    "branch": "main",
    "setup_commands": ["pip install -r requirements.txt"],
    "memory_limit": "2g",
    "cpu_limit": 2.0,
    "timeout_seconds": 1800
  }'
```

### Via Templates

Templates are reusable sandbox configurations. Create a template once, then launch instances from it:

```bash
# Create a template
curl -X POST http://localhost:8766/api/sandboxes/templates \
  -H "Authorization: Bearer hs_your_key" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "python-dev",
    "image": "python:3.12-slim",
    "repo_url": "https://github.com/your-org/your-repo",
    "setup_commands": ["pip install -r requirements.txt"],
    "memory_limit": "4g"
  }'

# Launch from template
curl -X POST http://localhost:8766/api/sandboxes/templates/{template_id}/launch \
  -H "Authorization: Bearer hs_your_key"
```

Templates can be referenced by tasks and schedules via the `sandbox_template_id` field.

### Reusing a Sandbox Across Request Tasks

By default, every daemon task gets an isolated sandbox. For a multi-step request
whose later tasks intentionally build on the same workspace, assign the same
approved `sandbox_template_id` to each task and set
`sandbox_overrides={"reuse_within_request": true}`.

The tasks must use strictly increasing `sequence_order` values. Lucent only
reuses a live sandbox created by an earlier sequence level, so tasks in the same
parallel batch never share a mutable container. The sandbox is retained while a
later reusable task remains and is destroyed after the final task finishes.

```text
task 1: sequence_order=0, sandbox_template_id=<template>,
        sandbox_overrides={"reuse_within_request": true}
task 2: sequence_order=1, sandbox_template_id=<same template>,
        sandbox_overrides={"reuse_within_request": true}
```

---

## Devcontainer Support

Lucent automatically detects and applies [devcontainer](https://containers.dev/) configurations when a sandbox clones a repository. This means repos that already have a `.devcontainer/devcontainer.json` will have their development environment set up automatically — no extra configuration needed.

### How Detection Works

After a repository is cloned into the sandbox, Lucent checks for a devcontainer config in this order:

1. `.devcontainer/devcontainer.json` (standard path)
2. `.devcontainer.json` (root-level alternative)

The first file found is parsed and applied. If neither exists, the sandbox continues with just the user-specified setup commands.

### What Happens When a Devcontainer Is Detected

The sandbox creation flow with devcontainer support:

```
1. Create container with base image
2. Clone repository
3. Detect devcontainer.json
4. If devcontainer specifies a different image → rebuild container with that image
5. If devcontainer specifies a Dockerfile → build image and rebuild container
6. Run lifecycle commands (onCreateCommand → updateContentCommand → postCreateCommand)
7. Apply environment variables from containerEnv and remoteEnv
8. Run user-specified setup_commands (from API request)
9. Mark sandbox as READY
10. Run postStartCommand (after READY status)
```

### Supported Fields

| Field | Type | Supported | Notes |
|-------|------|-----------|-------|
| `image` | string | ✅ | Triggers container rebuild with the specified image |
| `build.dockerfile` | string | ✅ | Builds the Dockerfile inside the sandbox |
| `build.context` | string | ✅ | Build context directory (default: `.devcontainer`) |
| `build.args` | object | ✅ | Passed as `--build-arg` to `docker build` |
| `dockerFile` | string | ✅ | Legacy field, same as `build.dockerfile` |
| `onCreateCommand` | string/list/object | ✅ | Runs first during setup |
| `updateContentCommand` | string/list/object | ✅ | Runs after onCreateCommand |
| `postCreateCommand` | string/list/object | ✅ | Runs after updateContentCommand |
| `postStartCommand` | string/list/object | ✅ | Runs after sandbox is marked READY |
| `postAttachCommand` | string/list/object | ⚠️ | Parsed but not executed (no attach concept) |
| `containerEnv` | object | ✅ | Environment variables set in the container |
| `remoteEnv` | object | ✅ | Overlaid on top of containerEnv |
| `forwardPorts` | int[] | ✅ | Stored for reference; port forwarding depends on network mode |
| `remoteUser` | string | ✅ | Stored for reference |
| `features` | object | ⚠️ | Parsed and stored but **not installed** (see Limitations) |

### Command Formats

Lifecycle commands (`onCreateCommand`, `postCreateCommand`, etc.) accept three formats per the devcontainer spec:

**String** — runs as a single shell command:
```json
"onCreateCommand": "npm install"
```

**Array** — joined into a single command:
```json
"onCreateCommand": ["npm", "install"]
```

**Object** — each value runs as a separate command, in insertion order:
```json
"postCreateCommand": {
  "install": "npm install",
  "db": "npm run db:setup",
  "seed": "npm run db:seed"
}
```

### Lifecycle Command Execution Order

Commands execute in the order defined by the devcontainer spec:

```
┌─────────────────────┐
│ 1. onCreateCommand  │  First-time container setup
├─────────────────────┤
│ 2. updateContent    │  Content/dependency updates
│    Command          │
├─────────────────────┤
│ 3. postCreate       │  Post-setup tasks
│    Command          │
├─────────────────────┤
│ 4. (user setup_     │  Your API-specified commands
│    commands)        │
├─────────────────────┤
│  ── SANDBOX READY ──│
├─────────────────────┤
│ 5. postStartCommand │  Runs after READY status
└─────────────────────┘
```

Environment variables from `containerEnv` and `remoteEnv` are merged (remoteEnv wins on conflicts) and passed to every lifecycle command as an `env` prefix.

### Limitations and Unsupported Features

| Feature | Status | Details |
|---------|--------|---------|
| **Dev container features** | Not supported | `features` are parsed but not installed. Devcontainer features require the `devcontainer` CLI, which is not bundled. Use setup commands as a workaround. |
| **Docker Compose** | Not supported | `dockerComposeFile` and multi-container setups are not handled. |
| **postAttachCommand** | Not executed | Sandboxes have no attach/detach lifecycle. The field is parsed for reference only. |
| **Mounts / volumes** | Not supported | `mounts` and `workspaceMount` fields are ignored for security. |
| **GPU / privileged mode** | Not supported | `--privileged`, `--gpus`, and `capAdd` are ignored. Sandboxes run unprivileged. |
| **VS Code extensions** | Not applicable | `customizations.vscode.extensions` is ignored. |
| **Port forwarding** | Partial | `forwardPorts` are stored but actual port mapping depends on the sandbox network mode (`none`, `bridge`, or `allowlist`). |
| **Dockerfile build failures** | Non-fatal | If a devcontainer Dockerfile fails to build, the sandbox continues with the base image and logs a warning. |

### Workarounds for Unsupported Features

**Features**: Install what you need via `onCreateCommand`:
```json
{
  "image": "ubuntu:22.04",
  "onCreateCommand": "apt-get update && apt-get install -y git python3 python3-pip"
}
```

**Docker Compose**: Use a single-container config with setup commands to initialize services:
```json
{
  "image": "python:3.12",
  "postCreateCommand": "pip install -r requirements.txt"
}
```

### Example Devcontainer Configs

#### Python Project

```json
{
  "image": "python:3.12-slim",
  "onCreateCommand": "pip install --upgrade pip",
  "postCreateCommand": "pip install -e '.[dev]'",
  "containerEnv": {
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1"
  }
}
```

#### Node.js Project

```json
{
  "image": "node:20",
  "onCreateCommand": "npm ci",
  "postCreateCommand": "npm run build",
  "postStartCommand": "npm run dev",
  "containerEnv": {
    "NODE_ENV": "development"
  },
  "forwardPorts": [3000]
}
```

#### Custom Dockerfile

```json
{
  "build": {
    "dockerfile": "Dockerfile.dev",
    "context": ".",
    "args": {
      "PYTHON_VERSION": "3.12"
    }
  },
  "postCreateCommand": {
    "deps": "pip install -r requirements.txt",
    "db": "python manage.py migrate"
  },
  "containerEnv": {
    "DATABASE_URL": "sqlite:///db.sqlite3"
  },
  "remoteUser": "appuser"
}
```

#### Multi-Step Setup

```json
{
  "image": "ubuntu:22.04",
  "onCreateCommand": {
    "system": "apt-get update && apt-get install -y python3 python3-pip nodejs npm",
    "python": "pip3 install poetry",
    "node": "npm install -g pnpm"
  },
  "updateContentCommand": "poetry install && pnpm install",
  "postCreateCommand": {
    "build": "pnpm run build",
    "test": "poetry run pytest --co -q"
  },
  "containerEnv": {
    "POETRY_VIRTUALENVS_IN_PROJECT": "true"
  }
}
```

### Inspecting Devcontainer Results

After sandbox creation, the response includes a `devcontainer` field (if one was detected) with a summary:

```json
{
  "id": "abc123",
  "name": "my-sandbox",
  "status": "ready",
  "devcontainer": {
    "image": "node:20",
    "build_dockerfile": null,
    "remote_user": "node",
    "forward_ports": [3000],
    "features": [],
    "lifecycle_commands": {
      "onCreateCommand": ["npm ci"],
      "postCreateCommand": ["npm run build"],
      "updateContentCommand": [],
      "postStartCommand": ["npm run dev"]
    },
    "env_var_count": 1
  }
}
```

> **Note**: The `devcontainer` summary is available on the `SandboxInfo` object returned internally. The REST API response (`SandboxResponse`) includes `id`, `name`, `status`, `container_id`, timestamps, and `error`. Use the `/exec` endpoint to inspect the sandbox environment directly if needed.

---

## Resource Limits

| Parameter | Default | Range | Description |
|-----------|---------|-------|-------------|
| `memory_limit` | `2g` | 1m–99999t | Container memory limit |
| `cpu_limit` | `2.0` | 0.1–16 | CPU core limit |
| `disk_limit` | `10g` | 1m–99999t | Disk space limit (platform-dependent) |
| `timeout_seconds` | `1800` | 60–86400 | Auto-destroy timeout |

`disk_limit` is enforced only where the platform provides a quota: Docker uses
the storage driver's quota support (the limit is skipped with a warning when the
driver does not support it) and Kubernetes applies it as the workspace
`emptyDir.sizeLimit`. **ACI cannot enforce `disk_limit`** — a container group's
`emptyDir` has no size quota — so the value is accepted but best-effort only.
ACI also clamps CPU and memory requests to the container-group maximum.

## Network Modes

Network modes are **platform-dependent** — they are not one policy implemented
three ways. Treat the mode name as intent and check what the active backend can
enforce.

| Mode | Docker | Kubernetes | ACI |
|------|--------|------------|-----|
| `none` | No network access (`--network none`) | Default-deny egress NetworkPolicy | Private group with no public endpoint, but egress is governed by the **subnet NSG**. ACI has no per-group network policy. |
| `bridge` | Full egress through Docker's bridge network | No egress NetworkPolicy (full egress) | Same private group; egress is governed by the subnet NSG. |
| `allowlist` | In-container iptables allows only `allowed_hosts`, DNS, and established flows. Requires `NET_ADMIN` and iptables in the image; fails closed if it cannot be applied. | Egress NetworkPolicy to `allowed_hosts`, DNS, and the Lucent API host; requires a CNI that enforces NetworkPolicy. | **Cannot be enforced per sandbox.** Creation fails closed unless `LUCENT_SANDBOX_ACI_ALLOW_SUBNET_EGRESS=1` acknowledges that the whole subnet's NSG — not this sandbox — controls egress. |

On ACI, `none` and `bridge` differ only in intent: the container group is
always private and has no public IP, but ACI cannot attach a network policy to
a group, so actual reachability is whatever the delegated subnet's NSG permits.
Do not rely on `none` for egress isolation on ACI.

### Reaching Lucent from a sandbox (`lucent-api-client`)

A script that declares `tool_access` calls Lucent's MCP endpoint from inside
its sandbox. The endpoint it is given is
`http://host.docker.internal:8766/mcp` (injected as `LUCENT_MCP_URL`), so the
sandbox needs a route to the Docker host gateway, and the server's
DNS-rebinding allowlist must accept that `Host` header
(`LUCENT_MCP_ALLOWED_HOSTS`, default `lucent,host.docker.internal`).

The reusable `lucent-api-client` template encodes the working configuration:

| Field | Value |
|---|---|
| `image` | `lucent-sandbox:base` |
| `network_mode` | `allowlist` |
| `allowed_hosts` | `["host.docker.internal"]` |
| `extra_hosts` | `{"host.docker.internal": "host-gateway"}` |
| `memory_limit` / `cpu_limit` | `1g` / `1.0` |
| `timeout_seconds` | `1800` (the minted key's TTL is capped at 3600 s) |
| `setup_commands`, `env_vars` | none |

`extra_hosts` is required on Linux hosts: without the `host-gateway` mapping a
container cannot resolve `host.docker.internal`. The template is created as a
proposal (`status = proposed`); approve it before assigning it to a task.

What each network mode means for reaching Lucent:

| Mode | Reachability |
|---|---|
| `none` | No route to Lucent. A declared tool access still mints a key, but every call fails; use `none` only for scripts that need no tools. |
| `bridge` | Reaches the host gateway once `host.docker.internal` resolves (`extra_hosts` on Linux, automatic on Docker Desktop). Egress to every other destination is open too. |
| `allowlist` | Reaches Lucent when `allowed_hosts` names `host.docker.internal` **and** the `extra_hosts` mapping exists. The in-container iptables policy accepts only the gateway on Lucent's port (8766) — other host services such as Postgres on 5433 and Ollama on 11434 stay unreachable — plus DNS. An allowlist of public hosts only does not reach Lucent. |

On Kubernetes there is no `host.docker.internal`; allowlist the in-cluster
service (`lucent:8766`) and add that name to `LUCENT_MCP_ALLOWED_HOSTS`. On ACI
the allowlist is not enforced per sandbox, so reachability is whatever the
delegated subnet's NSG permits.

## MCP Bridge Runtime

Task sandboxes run the Lucent MCP bridge in a separate, isolated sidecar. The
sidecar supplies the trusted Python runtime, so MCP works without installing
Python or bridge code into an arbitrary sandbox image such as `postgres`.
The user container receives only `LUCENT_SANDBOX_MCP_ENABLED`; bridge source
and credentials are confined to the sidecar. Operators can override the trusted
bridge image with `LUCENT_SANDBOX_BRIDGE_IMAGE`.
The bridge is enabled only for task-linked sandboxes and always uses a
Lucent-issued, task-scoped key. Caller-supplied values for bridge routing and
credential environment keys are ignored.
Bridge routing and credentials are provisioned by Lucent, so caller-supplied
values for those environment keys are ignored.

The sidecar shares the sandbox network namespace so the user image can reach
the bridge on `127.0.0.1`. The bridge still requires network egress to the
Lucent API, so use `bridge`, or an `allowlist` that includes the Lucent API
hostname, when MCP tools must function. On ACI that egress must also be
permitted by the subnet NSG; `allowlist` is not enforced per sandbox there.

## Lifecycle

1. **CREATING** — Container is being set up
2. **READY** — Container is running and setup complete
3. **STOPPED** — Backend suspended the sandbox and its state is preserved for a
   later resume (Docker). On ACI a stop **destroys** the container group and its
   `/workspace` data, so the sandbox is recorded as **DESTROYED** instead.
4. **FAILED** — Creation or setup failed (check `error` field)
5. **DESTROYED** — Container permanently removed, including its workspace
