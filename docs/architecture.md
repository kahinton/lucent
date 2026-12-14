# Architecture

Lucent is an MCP server with persistent memory, autonomous task execution, and a web dashboard — all served from a single process on a single port.

## High-Level Overview

```
┌─────────────────────────────────────────────────────┐
│                   Lucent Server                      │
│                                                      │
│  ┌──────────┐  ┌──────────┐  ┌────────────────────┐ │
│  │ MCP /mcp │  │ REST API │  │ Web UI (Jinja2)    │ │
│  │          │  │  /api/*   │  │  / /memories /...  │ │
│  └────┬─────┘  └────┬─────┘  └────────┬───────────┘ │
│       │              │                 │              │
│  ┌────┴──────────────┴─────────────────┴───────────┐ │
│  │              Service Layer                       │ │
│  │  Memory · Requests · Schedules · Definitions     │ │
│  └─────────────────────┬───────────────────────────┘ │
│                        │                              │
│  ┌─────────────────────┴───────────────────────────┐ │
│  │              PostgreSQL (via asyncpg)            │ │
│  └─────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────┐
│                   Daemon Process                     │
│  Cognitive · Dispatch · Scheduler · Autonomic loops  │
│  Communicates via MCP tools → Lucent Server          │
└─────────────────────────────────────────────────────┘
```

## Source Layout

```
src/lucent/
├── server.py           # Unified server entry point (MCP + API + Web)
├── auth.py             # User context management (ContextVars)
├── auth_providers.py   # Pluggable auth backends + session management
├── access_control.py   # Access control policies and enforcement
├── mode.py             # Deployment mode (personal/team)
├── model_registry.py   # LLM model catalog (20+ models, providers, categories)
├── rate_limit.py       # API key rate limiting
├── rbac.py             # Role-based access control
├── security.py         # Security utilities (CSRF, headers, validation)
├── license.py          # License key verification
├── constants.py        # Shared constants
├── logging.py          # Structured logging configuration
├── telemetry.py        # OpenTelemetry setup
├── metrics.py          # Metrics collection
├── url_validation.py   # SSRF-safe URL validation
├── api/
│   ├── app.py          # FastAPI application
│   ├── deps.py         # Authentication dependencies
│   ├── models.py       # API request/response models
│   └── routers/
│       ├── memories.py      # Memory CRUD endpoints
│       ├── search.py        # Search endpoints
│       ├── requests.py      # Request/task tracking endpoints
│       ├── reviews.py       # Review workflow endpoints
│       ├── schedules.py     # Schedule management endpoints
│       ├── definitions.py   # Agent/skill definition endpoints
│       ├── sandboxes.py     # Sandbox instance + template endpoints
│       ├── users.py         # User management endpoints
│       ├── organizations.py # Organization endpoints
│       ├── groups.py        # Group management endpoints
│       ├── audit.py         # Audit log endpoints
│       ├── access.py        # Access tracking endpoints
│       ├── chat.py          # Streaming chat endpoint
│       ├── secrets.py       # Secret storage endpoints
│       ├── export.py        # Memory export/import endpoints
│       ├── admin_models.py  # Model registry admin endpoints
│       ├── daemon_tasks.py  # Daemon task management endpoints
│       └── daemon_messages.py # Daemon messaging endpoints
├── web/
│   ├── routes/         # Web UI route handlers
│   │   ├── dashboard.py     # Dashboard overview
│   │   ├── memories.py      # Memory management UI
│   │   ├── requests_routes.py # Request/task tracking UI
│   │   ├── definitions.py   # Agent/skill definition UI
│   │   ├── schedules.py     # Schedule management UI
│   │   ├── sandboxes.py     # Sandbox management UI
│   │   ├── daemon.py        # Daemon review queue UI
│   │   ├── secrets.py       # Secret storage UI
│   │   ├── groups.py        # Group management UI
│   │   ├── admin.py         # Admin pages
│   │   ├── auth.py          # Login/setup pages
│   │   ├── chat.py          # Chat interface
│   │   ├── settings.py      # User settings
│   │   └── audit.py         # Audit log viewer
│   ├── static/         # CSS, JavaScript, and vendor assets
│   └── templates/      # Jinja2 templates
├── db/
│   ├── pool.py         # Connection pool + migration runner
│   ├── memory.py       # Memory repository (CRUD + search)
│   ├── requests.py     # Request/task repository + event tracking
│   ├── reviews.py      # Review repository
│   ├── schedules.py    # Schedule repository + cron parser
│   ├── definitions.py  # Agent/skill definition repository
│   ├── sandbox.py      # Sandbox instance repository
│   ├── sandbox_template.py # Sandbox template repository
│   ├── user.py         # User repository
│   ├── audit.py        # Audit log + versioning repository
│   ├── api_key.py      # API key repository
│   ├── access.py       # Access tracking repository
│   ├── organization.py # Organization repository
│   ├── groups.py       # Group repository
│   ├── integrations.py # Integration repository
│   ├── models.py       # Database model definitions
│   ├── types.py        # TypedDict definitions
│   └── migrations/     # SQL migration files (auto-applied on startup)
├── sandbox/
│   ├── manager.py      # Sandbox lifecycle management
│   ├── backend.py      # Abstract sandbox backend interface
│   ├── docker_backend.py # Docker container implementation
│   ├── devcontainer.py # DevContainer support
│   ├── k8s_backend.py  # Kubernetes backend (stub)
│   ├── mcp_bridge.py   # MCP bridge for sandbox communication
│   ├── output.py       # Output capture and formatting
│   └── models.py       # SandboxConfig, SandboxInfo, ExecResult
├── llm/
│   ├── engine.py       # Abstract LLM engine interface
│   ├── engine_registry.py # Data-driven engine registry (kinds, capabilities, specs)
│   ├── engine_resolution.py # Backend-aware engine resolution
│   ├── engine_credentials.py # Per-engine config field schemas
│   ├── engine_injection.py # Local-provider → engine injection
│   ├── local_providers.py # Registry of local/OSS model providers
│   ├── mcp_translate.py # MCP config → engine-native shapes
│   ├── copilot_engine.py # GitHub Copilot SDK implementation
│   ├── claude_code_engine.py # Claude Agent SDK implementation
│   ├── codex_engine.py # OpenAI Codex SDK implementation
│   ├── langchain_engine.py # LangChain multi-provider implementation (general llm_access engine)
│   ├── factory.py      # Engine selection via the registry
│   ├── mcp_bridge.py   # MCP bridge for LLM tool access
│   └── model_engine_validation.py # Model-engine compatibility checks
├── secrets/
│   ├── base.py         # Abstract secret provider interface
│   ├── builtin.py      # Built-in Fernet encryption provider
│   ├── transit.py      # OpenBao Transit provider
│   ├── vault.py        # HashiCorp Vault provider
│   ├── aws.py          # AWS Secrets Manager provider
│   ├── azure.py        # Azure Key Vault provider
│   ├── registry.py     # Provider registry and auto-detection
│   └── utils.py        # Encryption utilities
├── integrations/
│   ├── base.py         # Abstract integration interface
│   ├── adapters.py     # Integration adapter implementations
│   ├── slack_adapter.py # Slack-specific adapter
│   ├── service.py      # Integration service layer
│   ├── router.py       # Integration API router
│   ├── webhooks.py     # Webhook handling
│   ├── identity.py     # User identity linking
│   ├── encryption.py   # Integration credential encryption
│   ├── middleware.py    # Integration middleware
│   ├── models.py       # Integration data models
│   └── repositories.py # Integration data access
├── tools/
│   ├── memories.py     # Memory MCP tools
│   ├── requests.py     # Request/task MCP tools
│   ├── schedules.py    # Schedule MCP tools
│   └── definitions.py  # Agent/skill definition MCP tools
├── services/
│   └── mcp_discovery.py # MCP server discovery
├── models/             # Pydantic models (memory, user, organization, audit, validation)
└── prompts/            # System prompt templates
```

## LLM Engines and Backends

Engines come in two **kinds**, described in a single data-driven registry
(`lucent.llm.engine_registry`):

- **`llm_access`** — `langchain`, the general LLM layer. Lucent owns the tool
  loop (`langchain_engine._run_with_tools` + `MCPToolBridge`).
- **`coding_agent`** — product harnesses that bring their own agent loop, tools,
  and auth: `copilot` (GitHub Copilot SDK), `claude_code` (Claude Agent SDK),
  and `codex` (OpenAI Codex SDK).

Each `EngineSpec` carries capability flags (`native_agent_loop`, `mcp`,
`resume`, `attachments`, `hooks`, `managed_tools`, `expected_surface`,
`reasoning_effort`, `injection`, `discovery`). Call sites branch on capabilities
rather than engine-name strings, so adding an engine is a single spec plus its
module.

| Capability | `langchain` | `copilot` | `claude_code` | `codex` |
|------------|-------------|-----------|---------------|---------|
| Native agent loop | no | yes | yes | yes |
| MCP | yes | yes | yes | yes |
| Provider-native resume | no (replays message history) | yes | yes | yes |
| Declarative hooks | yes | no (accepted and ignored) | no | no |
| Managed tools | yes | no | no | no || Reasoning effort | yes | yes | no | yes |
| Catalog discovery | yes | yes | **no** | yes |

`claude_code` reports `discovery: false` because the Claude Agent SDK exposes no
catalog call — only a `model` option you pass in. Its providers therefore come
from `provider_support` alone. Claiming discovery there would advertise a
capability the engine cannot deliver.

### How catalog discovery is dispatched

A provider is discovered in one of two ways, and the choice is now consistent:

- **Vendor APIs** (`openai`, `anthropic`, `google`, `ollama`) are discovered in
  `ModelDiscoveryService` with plain HTTP against each vendor's catalog endpoint.
  There is nothing engine-specific about them.
- **Engine harnesses** (`copilot`, `codex`) report their own lists through
  `EngineSpec.discover`. Discovery never learns an engine name: a provider that
  matches an engine with a hook is asked for its catalog.

The hook returns plain dicts, so engine modules never import `model_discovery`
(which imports them). Discovery gates the call on `engine_availability`, because
some engines can fail in ways an unattended sweep must not trigger.

#### Copilot's CLI

The Copilot SDK resolves its CLI in three steps: `COPILOT_CLI_PATH` or `PATH`, a
bundle already cached under `~/.cache/github-copilot-sdk`, and finally a download
of the pinned runtime archive. That last step buffers the whole ~87 MB package in
memory before extracting it, so on a memory-constrained host the process is
SIGKILLed mid-download **with no traceback** — indistinguishable from a crash, and
the container simply restarts.

Two things follow, both implemented in `lucent/llm/copilot_engine.py`:

- `copilot_cli_status()` answers "would provisioning work here" by checking the
  cache and, if empty, the available memory, instead of assuming an importable SDK
  means a runnable engine. Availability and the discovery sweep are gated on it.
- `_provision_coding_engine_clis()` warms the cache during startup, so the
  download happens off the request path.


### Model → provider → engines

Every model record carries a `provider`, which names the catalog that owns the
row. The `engine` stored on the model (`models.engine`) is only that model's
**preferred default engine** — it does not restrict which engines can run it.

A model id is **not** provider-scoped, and that has a consequence: the same
model legitimately appears in several catalogs. Copilot and Codex both report
`gpt-5.6-terra`; OpenAI and Copilot both report `gpt-5.1`. Because `models.id`
is the primary key, those are one row, and `provider` can only name one owner.

So engine compatibility comes from two places, both reported in the API as a
model's `engines` / `compatible_engines`:

1. the engine's declared `provider_support` (derived — LangChain covers the
   native APIs), and
2. `model_engine_catalogs` (migration 151) — engines that enumerated the model
   in their *own* catalog.

The second is what an engine-first view needs. Discovery writes it on every
sync, so a Copilot-owned row also records that Codex offered it. A coding
engine's own catalog is discovered through its `EngineSpec.discover` hook; the
same write path refuses to reassign a row owned by another provider (the overlap
is reported as `provider_conflicts` instead of silently re-homing the model).

Compatibility is derived from each engine spec's `provider_support` and exposed
as the controlled map:

| Provider | Compatible engines |
|---|---|
| `anthropic` | `langchain`, `copilot`, `claude_code` |
| `codex` | `codex` |
| `copilot` | `copilot` |
| `google` | `langchain`, `copilot` |
| `lmstudio` | `copilot`, `codex` |
| `ollama` | `langchain`, `copilot`, `claude_code`, `codex` |
| `openai` | `langchain`, `copilot`, `codex` |
| `xai` | `copilot` |

`custom` has no engine yet and is omitted from `provider_engine_map` (call it
with `include_unsupported=True` to see it with an empty list).

Default engine resolution: an explicit default entry (`ollama` → `langchain`),
then the deployment's configured default engine (`LUCENT_LLM_ENGINE`, `langchain`
by default) when compatible, then `langchain`, then the first compatible engine.

Engines are **drivers**; backends are **composition**. `langchain` is the general
driver and the default. `copilot`, `claude_code`, and `codex` are coding-agent
harnesses that bring their own loop and can enumerate their own catalogs. The
overlap between them (running Claude Code against a local Ollama server, say) is
expressed as a backend, not by teaching model rows about engines.

`model_execution_catalog` (`lucent.llm.backend_selection`) builds the
model-centric presentation shared by MCP and admin surfaces:

- `provider_engine_map` — the map above.
- `models[]` — each model's `provider`, `provider_label`, `default_engine`,
  and compatible `engines[]` entries with `engine`, `display_name`, `default`,
  `available`, `kind`, and configured `backends[]`.
- `execution_targets[]` — flat `{model, provider, engine, engine_display,
  backend_id, backend_name, available, default}` rows. This is the preferred
  selection surface: callers pass a row's `model` and `backend_id` to
  `create_task`, or omit both for default routing. Decision models have no
  execution targets.

A **backend** (`backends` table, migration 136) binds one engine to one provider
family with non-secret `config` and secret references. `BackendRepository` and
`resolve_backend_for_model` implement resolution; `lucent.llm.engine_resolution`
applies it in precedence order: requested backend → task pin
(`tasks.backend_id`) → the model's own backend or `(engine, provider)` match →
task-type auto-routing (`models.engine_auto_route`) → default engine resolution.
A model/backend pairing is valid only when the model's `provider` equals the
backend's `provider`; `validate_backend_selection` and
`validate_engine_override` enforce this, and backend creation validates the
engine/provider pairing through the same map.

Engines resolve provider credentials per call from the request organization
(`audit_context["organization_id"]`), so per-name engine singletons stay
stateless and never leak one tenant's credentials to another.

### Coding engines and local providers

`copilot`, `claude_code`, and `codex` are `coding_agent` engines, each a thin
adapter over an official Python SDK (`github-copilot-sdk`, `claude-agent-sdk`,
`openai-codex`) that bring their own bundled CLI and agent loop. They emit the
same normalized `SessionEvent` stream as the LangChain engine, so chat, the
daemon, event persistence, and tool audit are engine-agnostic.

Local (OSS) providers are described in `llm/local_providers.py`: each declares
the API surfaces it exposes (`openai` / `anthropic` / `codex-oss`), and
`llm/engine_injection.py` translates a provider into the wording each engine
understands — Copilot BYOK `provider=` kwargs, Claude Code `ANTHROPIC_BASE_URL`
env, or Codex `model_provider`. Because the mapping is surface-based, a new
self-hosted provider (LM Studio, vLLM, a LiteLLM gateway) is a single spec with
no engine changes. The resolved backend reaches the engine through
`audit_context["engine_backend"]`.

LangChain's own provider surface is described separately in
`llm/langchain_providers.py`: one spec per integration (package to probe, whether
it takes `api_key`/`base_url`, its base-URL env var). The engine registry unions
the installed packages into its provider set, so `pip install langchain-groq`
adds `groq` to every provider→engine answer without a code change, and the
`custom` spec maps an operator's OpenAI-compatible endpoint onto LangChain's
`openai` integration with a per-backend base URL.

## Memory System

### Memory Types

| Type | Purpose | Key Metadata |
|------|---------|--------------|
| **experience** | Store interactions and their outcomes | context, outcome, lessons_learned |
| **technical** | Code patterns, solutions, technical knowledge | language, code_snippet, repo, filename |
| **goal** | Track long-term objectives | status, deadline, milestones, blockers |
| **individual** | Information about people | name, relationship, organization, preferences |

### Importance Scale

| Rating | Level | Use For |
|--------|-------|---------|
| 1-3 | Routine | Minor details, temporary context |
| 4-6 | Useful | Standard practices, general knowledge |
| 7-8 | Important | Key decisions, significant learnings |
| 9-10 | Critical | Essential knowledge, major breakthroughs |

### Search

- **`search_memories`** — hybrid lexical + semantic relevance search over memory content and tags, with the full filter set (tags, date range, specific IDs).
- **`search_memories_full`** — the *same* retrieval engine with a required query and a smaller filter set (username, type, importance, pagination). It is not a broader field set: `metadata` is not ranked, and neither tool matches on it.

The engine combines: full-text `ts_rank_cd` (dominant term, weight 0.50), an all-query-terms-present bonus (0.20), `pg_trgm` `word_similarity` over content and tags (0.20), and a whole-query `ILIKE` bonus (0.10), gated by a term-coverage floor (at least `ceil(terms × 0.67)` of the query's stemmed terms, capped at 3) plus an absolute 0.30 relevance floor, with short-query and exact-substring escape hatches. When `LUCENT_SEARCH_VECTOR_ENABLED` is on and the encoder is available, a local vector arm scores each embedded row as `0.70 × lexical + 0.30 × cosine similarity`; rows with a NULL embedding or one written by a different model fall back to their lexical score unchanged, so un-backfilled rows are neutral rather than penalised. A current-model cosine similarity of 0.55 or more can also admit a paraphrase-only hit that the lexical gate would reject. The model is fastembed `BAAI/bge-small-en-v1.5` (384-dim, L2-normalised).

### Versioning

Every memory update is versioned. Use `get_memory_versions` to browse history and `restore_memory_version` to roll back.

## MCP Tools

### Memory Tools

| Tool | Purpose |
|------|---------|
| `create_memory` | Create a new memory with type, content, tags, importance, and metadata |
| `get_memory` | Retrieve a full memory by its UUID |
| `get_memories` | Retrieve multiple memories by ID in a single call |
| `update_memory` | Update an existing memory |
| `delete_memory` | Soft delete a memory (can be recovered) |
| `search_memories` | Hybrid lexical + semantic relevance search with tags/date/ID filters |
| `search_memories_full` | Same engine, required query, fewer filters (username/type/importance) |
| `get_existing_tags` | List all tags with usage counts |
| `get_tag_suggestions` | Fuzzy search for similar existing tags |
| `get_memory_versions` | Browse version history for a memory |
| `restore_memory_version` | Restore a memory to a previous version |
| `get_current_user_context` | Get the current user's info and individual memory |

### Request & Task Tools

| Tool | Purpose |
|------|---------|
| `create_request` | Create a tracked work request; pass `task_plan` to author its whole task list atomically |
| `create_task` | Add one task to an existing request (agent type, model, sandbox) |
| `update_request_decomposition` | Change whether the daemon's composer or the caller owns decomposition |
| `get_request_details` | Get request with tasks and events |
| `list_pending_requests` | List requests awaiting work |
| `list_active_work` | List all active requests with task status summaries |
| `list_pending_tasks` | List tasks ready for dispatch |
| `log_task_event` | Record an event in a task's timeline |
| `link_task_memory` | Link a memory to a task (created/read/updated) |
| `link_request_memory` | Link a memory to a request (goal/context/reference) |
| `cancel_task` | Cancel a task, interrupting the running session when there is one |
| `send_handoff` | Create a visible Handoff message, clarification, decision request, or workflow output for a user |
| `list_handoffs` | List open/responded/resolved Handoffs visible to the current/effective user |
| `get_handoff` | Retrieve one Handoff with its message thread and references |
| `resolve_handoff` | Close a Handoff after the daemon has processed the user's response |

### Workflow Tools

| Tool | Purpose |
|------|---------|
| `create_workflow` | Create a schedule, manual, webhook, or integration-event workflow |
| `list_workflows` | List workflows with optional status, enabled, and trigger filters |
| `get_workflow_details` | Get workflow config and run history |
| `create_schedule` | Compatibility alias for cron, interval, or one-time schedule rows |
| `list_schedules` | Compatibility schedule list |
| `get_schedule_details` | Compatibility schedule detail and run history |
| `toggle_schedule` | Enable or disable a schedule/workflow row |

### Definition Tools

| Tool | Purpose |
|------|---------|
| `create_agent_definition` | Create a new agent definition (starts as proposed) |
| `get_agent_definition` | Get full agent definition by ID |
| `list_agent_definitions` | List agents with optional status filter |
| `update_agent_definition` | Update an agent's name, description, or content |
| `delete_agent_definition` | Delete an agent definition |
| `create_skill_definition` | Create a new skill definition (starts as proposed) |
| `get_skill_definition` | Get full skill definition by ID |
| `list_skill_definitions` | List skills with optional status filter |
| `delete_skill_definition` | Delete a skill definition |
| `grant_skill_to_agent` | Grant a skill to an agent |
| `revoke_skill_from_agent` | Revoke a skill from an agent |
| `create_mcp_server_definition` | Register an external tool provider (MCP server) |
| `list_mcp_server_definitions` | List registered external tool providers |
| `grant_mcp_server_to_agent` | Grant external provider access to an agent |
| `revoke_mcp_server_from_agent` | Revoke external provider access from an agent |
| `create_tool_definition` | Propose a Lucent-executed managed tool (any runtime kind) for review |
| `list_tool_runtime_kinds` | List supported runtime kinds and built-in handlers |
| `list_tool_definitions` | List managed tool definitions |
| `get_tool_definition` | Get one managed tool definition by ID or name |
| `grant_tool_to_agent` | Grant a managed tool to an agent definition |
| `revoke_tool_from_agent` | Revoke a managed tool from an agent definition |
| `run_managed_tool` | Execute an approved, granted managed tool under its policy |
| `list_proposals` | List all pending proposals (agents, skills, hooks, tools, external providers) |

Approval and rejection of proposed definitions are human review actions and are handled through the web UI or authenticated REST API, not MCP tools.

### Review & Model Tools

| Tool | Purpose |
|------|---------|
| `create_review` | Create a review for a request or task |
| `list_reviews` | List reviews with filters |
| `list_available_models` | List models with providers, compatible engines, and execution targets |
| `list_engines` | List coding engines (Copilot / Claude Code / Codex) and their backends + models |

`list_available_models` returns `default_model`, `provider_engine_map`,
`models[]` (each with `provider`, `provider_label`, `default_engine`, and
`engines[]`), and the flat `execution_targets[]` list described above. Prefer
`execution_targets` when assigning work: pass its `model` and `backend_id` to
`create_task`.

`list_engines` returns `provider_engine_map`, plus per coding engine its
`available` flag, `supported_providers`, and `model_sources`, and the configured
backends (`id`, `name`, `provider`, `provider_label`, `provider_supported`,
`enabled`, `organization_id`, `default_model`, `models`). Each entry in a
backend's `models` carries `id`, `name`, `engine`, `backend_id`, and
`supports_tools` — the model's own default binding, which can differ from the
backend listing it. Ollama models are discovered with `engine=langchain` as
their default, so a model name alone resolves to LangChain;
`create_task(backend_id=...)` is what selects another compatible engine.

### Export & Import Tools

| Tool | Purpose |
|------|---------|
| `export_memories` | Export memories with full content (no truncation) |
| `import_memories` | Import memories from a JSON payload |

### Daemon-Internal Tools

| Tool | Purpose |
|------|---------|
| `claim_task` | Atomically claim a pending task (daemon use) |
| `release_claim` | Release a claimed task back to pending (daemon use) |
| `create_daemon_task` | Create a task for daemon processing (legacy — prefer `create_request` + `create_task`) |

### Tool Parameters

#### create_memory

```
Arguments:
- type (required): experience | technical | goal
- content (required): Main content of the memory
- username: Owner username (defaults to authenticated user)
- tags: List of categorization tags
- importance: Rating 1-10 (default: 5)
- related_memory_ids: UUIDs of related memories
- metadata: Type-specific metadata object
```

> **Note:** `individual` memories cannot be created directly — they are
> automatically created when a user account is added to the system.

#### update_memory

```
Arguments:
- memory_id (required): UUID of the memory to update
- content: New content (replaces existing)
- tags: New list of tags (replaces existing)
- importance: New importance rating 1-10
- related_memory_ids: New list of related UUIDs (replaces existing)
- metadata: New metadata object (replaces existing, must match memory type schema)
```

Only the memory owner can update it. All changes are versioned — use `get_memory_versions` and `restore_memory_version` to browse or roll back.

#### search_memories

```
Arguments:
- query: Hybrid relevance search query (optional — omit to browse/filter without text matching)
- username: Filter by username
- type: Filter by memory type
- tags: Filter by tags (any match)
- importance_min/max: Filter by importance range
- created_after/before: Filter by date range (ISO format)
- memory_ids: List of specific memory UUIDs to retrieve
- offset: Pagination offset (default: 0)
- limit: Results per page (default: 5, max: 50)
- include_archived: When false (default) and LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED is on, exclude archived/forgotten memories; when true, include them. With the flag off (the shipped default) this parameter has no effect.
```

#### search_memories_full

```
Arguments:
- query: Hybrid relevance search query (required — same engine as search_memories, over content and tags)
- username: Filter by username
- type: Filter by memory type
- importance_min/max: Filter by importance range
- offset: Pagination offset (default: 0)
- limit: Results per page (default: 5, max: 50)
- include_archived: When false (default) and LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED is on, exclude archived/forgotten memories; when true, include them. With the flag off (the shipped default) this parameter has no effect.
```

## System Prompts

Lucent provides prompt templates (in `src/lucent/prompts/`) to help LLMs use the memory system effectively:

- **`get_memory_system_prompt()`**: Comprehensive guidance on memory types, importance ratings, and best practices
- **`get_memory_system_prompt_short()`**: Condensed version for limited prompt space
- **`get_user_introduction_prompt()`**: Guidance for greeting users and personalizing interactions based on their individual memory

## Chat Sessions and Experience Capture

Lucent persists chat/embedded-chat sessions in `llm_sessions`, with transcript
rows in `llm_messages`, tool/event lineage in `llm_session_events`, and request
links in `llm_session_requests`. Chat-created requests carry origin pointers
back to the session/message that created them.

After assistant turns, Lucent runs a cheap deterministic session-significance
check to decide whether to create or update an `experience` memory tagged
`session-experience`. Capture is triggered by durable work signals such as
linked requests, mutating tools, substantial multi-turn transcripts, or
work-oriented session kinds. Trivial sessions — jokes, thanks, greetings, or
simple status checks without work side effects — are skipped.

When a session crosses the threshold, Lucent makes a summarization model call by
default to write the actual experience memory content. The summarizer's system
prompt is internal prompt content (a module constant in the chat router, not a
seeded skill — nothing grants it to an agent or shows it in the UI) and asks for
a narrative with `Session Summary`, `What Happened`, `Why It Matters`, and
`Follow-up` sections. Operators can disable this extra model call with
`LUCENT_SESSION_EXPERIENCE_SUMMARY_ENABLED=false`, in which case Lucent falls
back to a deterministic summary assembled from session metadata and transcript
previews. Lucent does not impose a fixed session-context character cap for this
summary path; choose a summary model with an appropriate context window for your
deployment.

The auto-captured experience stores useful metadata alongside the narrative:
`metadata.source = "llm_session"`, the `session_id`, linked request IDs,
observed tool names, capture score, summary mode/model, and the reason it
crossed the threshold. If a session continues, Lucent updates the existing
session experience instead of creating duplicates. Linked request IDs also
receive the experience memory as a `context` memory so the conversation can act
as glue between the user discussion, requests, tasks, outputs, and later
learning extraction.

## Managed Tool Runtime Kinds

A managed tool is a *declaration* with a security envelope. The envelope — owner,
agent grant, per-user consent, JSON input/output schemas, credential references,
network policy, resource limits, and the run ledger — is kind-agnostic. Only the
final step, producing a result, differs, so that step is a small plugin contract
(`src/lucent/services/tool_runtimes/`).

| Kind | Executor | Sandbox | Notes |
|---|---|---|---|
| `python` | Sandbox container | required | Arbitrary code; the only kind gated on `features.sandboxes_enabled` |
| `http` | Server process | none | One templated HTTPS request |
| `openapi` | Server process | none | One operation from a document stored at approval time |
| `builtin` | Server process | none | Reviewed handler from `builtin_tool_catalog.py` |

`ManagedToolExecutor` keeps every authorization decision and dispatches only after
the caller, kind feature gate, agent grant, role policy, and input schema have all
passed. A runtime receives an already-authorized request and never re-derives
permission, so adding a kind cannot add a second, drifting permission model.

Server-executed kinds share one egress policy (`tool_runtimes/http_policy.py` and
`outbound.py`): per-hop SSRF validation, a per-tool host allowlist that is an
additional restriction rather than a bypass, no HTTPS→HTTP downgrade, credential
headers dropped across origins, a disabled cookie jar, and streamed, bounded bodies.
See `docs/security-model.md`.

## Tool-Use Audit Log

Lucent stores operational tool-call telemetry in `tool_call_audit_log`. This is
explicitly **not memory content**: it is structured audit data used to understand
patterns in tool success/failure across sessions, models, agents, skills, and
requests. Learning memories can refer to insights derived from this data later,
but raw audit rows remain in the audit table.

The audit log records redacted/truncated previews of tool inputs and outputs,
status (`success`, `failed`, or `blocked`), failure class/message, duration, and
lineage fields when available:

- organization/user/API key
- LLM session, turn, message, and session event
- request/task/schedule run
- agent definition, agent type, and skill names
- model, reasoning effort, engine, provider
- MCP server/tool namespace/tool name

Capture paths include the LangChain MCP bridge, where tool execution is
programmatically observed for every MCP tool call, and normalized streaming
tool-result events for Copilot-style sessions in chat/daemon execution. This
catches allowed, blocked, exception-returning, and error-string tool calls even
when the model later recovers. The design favors consistent structured rows over
ad-hoc learning memories so future analysis can identify recurring failure
patterns by tool, model, agent, skill, request type, or session context.

Learning extraction uses this audit stream as a second source of improvement
signals. The scheduled learning task calls `analyze_tool_failure_patterns` and
only acts on repeated failures (default threshold: 3). When a pattern is strong
enough, it can call `propose_definition_improvement` to create a proposed
agent, skill, or hook definition with `proposal_reason` and
`proposal_evidence`. This keeps raw audit data out of memory while still giving
reviewers a clear explanation of why a change is being suggested. A common path
is: repeated failures by a code agent using a test tool → proposed focused skill
with tool-specific instructions → human approval → grant that skill to the code
agent.

Definition proposal rows support `proposal_reason` and `proposal_evidence` for
agents, skills, hooks, custom tools, and external tool providers. The definitions proposal UI renders
these fields so users can inspect the evidence before approval.

## Autonomous Daemon

The daemon runs as a separate process that communicates with the Lucent server over MCP. It operates four independent loops:

| Loop | Interval | Purpose |
|------|----------|---------|
| **Cognitive** | 15 min | Perceive → Reason → Decide → Act cycle. Reads system state, reasons about goals, creates requests/tasks via MCP tools |
| **Dispatch** | Event-driven | Claims pending tasks, resolves agent definitions, creates sandboxes, runs sub-agent LLM sessions, validates results |
| **Scheduler** | 60s | Checks for due schedules (cron/interval/once), advances schedule state, and creates request+task pairs when eligible work exists |
| **Autonomic** | ~2 hours | Background maintenance: memory cleanup, learning extraction, environment adaptation |

The dispatch loop uses PostgreSQL `LISTEN/NOTIFY` for near-instant task pickup (with 60s polling fallback). Multiple daemon instances can run in parallel — task claims are atomic.

### Running the Daemon

```bash
# Run continuously (all loops)
python -m daemon.daemon

# Run a single cognitive cycle and exit
python -m daemon.daemon --once

# Override cycle interval (in minutes)
python -m daemon.daemon --interval 30
```

### Request/Task Pipeline

The daemon uses a two-level work hierarchy:

1. **Requests** — the "what": created by users (MCP), schedules, or the cognitive loop
2. **Tasks** — the "how": execution units with agent type, model override, and sandbox config

Each task flows through: `pending` → `claimed` → `running` → `completed`/`failed`, with full event tracking visible on the Activity page.

Tasks carry an explicit **execution kind** (`task_kind`) plus a generic
`execution_config` payload. The registered kinds are `agent` (default),
`decision`, and `fusion`; the registry lives in `src/lucent/task_kinds.py` and
`list_task_kinds` exposes each kind's config schema, requirements, and examples
to agents. `agent_type` describes *who* does the work; `task_kind` describes
*how* it executes. Future deterministic executors (run-code, webhook, shell)
register there without a new task column. See
[Task Kinds](task-kinds-design.md).

Tasks can include **output contracts** — JSON Schema definitions that the daemon validates against before completing the task. Three failure modes are available: `fail`, `fallback`, or `retry_then_fallback`.

Tasks can also produce first-class **outputs** stored in `task_outputs` and
surfaced on the request detail page. Outputs are the user-facing deliverables
of work: GitHub issues/PRs, sent emails, generated docs, files, deployments,
memories, or generic artifacts from custom tools. `tasks.result` remains the
narrative execution report; `task_outputs` is the structured “what can I open
or use?” layer. Output types have built-in display affordances for known
providers and a generic fallback for extension tooling. Agents should record
outputs explicitly, but task completion also auto-extracts openable URLs from
plain text results, and post-completion request review checks that any remaining
deliverables are represented before approval.

Requests support a **review workflow**: when `LUCENT_REQUIRE_APPROVAL=true`, completed requests transition to `review` status for human approval. Reviewers can approve (→ `completed`) or reject with feedback (→ `needs_rework`).

#### Decomposition Ownership

A request is decomposed by exactly one authority. `requests.decomposition_mode`
records which, so the two can never race:

| Mode | Who writes tasks |
|---|---|
| `planner` (default) | The daemon's background composer, from the request text alone |
| `author` | The caller that created the request (typically a chat agent) |

The composer's candidate query requires `decomposition_mode = 'planner'` in
addition to "no tasks yet". Without that second condition, a chat agent that
authored a *partial* plan was invisible to the composer, which then appended a
second, divergent breakdown. The mode is sticky: any task authored from the
request's own originating session flips it to `author` permanently, so later
single-task additions cannot hand the request back to the composer.
`create_request(task_plan=[...])` writes the request and its whole plan in one
transaction and is the normal path when the steps are already known;
`create_task` remains for adding one task to an existing request.

#### Cancelling Running Work

Cancelling a claimed/running task cannot be a plain status write — the daemon
that claimed it still owns the row, and writing `cancelled` underneath it would
race that session's own completion. Instead `cancel_task` stamps
`tasks.cancel_requested_at` / `cancel_requested_by`, which fires
`pg_notify('task_cancel', ...)`. The owning daemon converts that into a
cancellation of exactly one provider session and then finalizes the task through
`finalize_requested_cancel`. Three properties make this safe:

- **Contained.** The cancel travels as a `TaskCancelledByUserError` raised only
  for sessions this instance deliberately cancelled; every other cancellation
  (shutdown, source reload) still unwinds the loop. Siblings and other requests
  are untouched.
- **Durable.** The columns are the source of truth. If the notification is
  dropped, the heartbeat sweep re-reads them; if the owning instance died, the
  stale-task reaper finalizes them once the claim expires.
- **Never resurrected.** `DISPATCHABLE_TASK_PREDICATE` excludes tasks with an
  outstanding cancel request, so a requeued-then-reaped cancel cannot start.

Cancelling a *request* stamps the same fields on every running child.

#### Reporting Back to the Conversation

A chat session that delegated work stays its supervisor. Two mechanisms carry
results back:

- **Push (migration 145).** Triggers on `tasks` and `requests` publish a
  content-free `lucent_subagent_report` notification when a task settles or a
  request reaches a state a person must act on. `lucent.services.subagent_reports`
  consumes it and writes a visible `subagent_report` event (the card, which
  survives reload), then **enqueues the outcome as inbox input** (migration 181)
  and asks the turn executor to drain that session. The event is not given a
  bespoke tool-free turn: it goes through the same builder, the same queue, and
  the same tool surface as a typed message, so a continuation can correct work
  instead of only describing it. See *Continuing the Conversation* below.
- **Catch-up sweep.** `pg_notify` is fire-and-forget: it reaches only sessions
  listening at that instant, so a transition during a restart or a dropped
  LISTEN connection produced no card and nothing retried it. The service runs a
  periodic sweep that re-derives the answer from durable state — every settled
  request a chat was told about, compared against the status it actually ended
  in — and reports what is missing. It is bounded to a recent window so a deploy
  cannot resurrect a historical backlog, with one deliberate exception: a
  request whose rework budget is spent never resolves itself, so it stays a
  standing obligation however old it is.
- **Failure detail.** A report that named no cause was not actionable, so a
  failure card quotes each failed task by name with its error, and a rework card
  quotes the review feedback. A request with its budget spent is reported as
  **blocked** rather than as another status tick: it bypasses the reply
  rate-limit and the idle-conversation cutoff, and the digest tells the next turn
  to act on it instead of waiting.
- **Pull.** `build_delegated_work_digest` injects a bounded summary of the
  session's non-terminal delegated requests into the next user turn's system
  prompt, so the model never answers "I have no way to know" about work it
  started. The chat's delegated-work panel polls
  `GET /api/chat/sessions/{id}/activity`, tightly only while something is
  running.

A request's **live progress card** is placed after the transcript row for the
turn that created it (`requests.origin_message_id`), and stays there for its
whole life — only its contents change as the task tree advances. It is inserted
at that anchor rather than appended to the thread, because an appended card made
every still-open request drift to the bottom and read as new activity on each
reload. The read model returns `origin_message_id` for exactly this purpose; a
request created outside a conversation (daemon, schedule) has no anchor and falls
back to the end of the thread.

Corrective instructions are kept out of the visible card text: the card body
renders verbatim in the transcript, so agent-facing guidance travels in a
separate `guidance` field consumed by the continuation's input text.

Reports are deliberately limited to **results**, not per-step progress:
task completion/failure/cancellation, and request review/completed/failed/
cancelled. Intermediate transitions stay in the task timeline.

#### Continuing the Conversation

A background completion must be able to *act*. Every established agent loop —
the Claude Agent SDK, the OpenAI Agents SDK `Runner`, VS Code's agent sessions —
solves this the same way: a unit of work enqueues input, and if the session is
idle the runner starts a turn for it and keeps going until the model replies with
nothing left to do. Lucent already had the in-turn tool loop and a blocking
`ask_user`; the only missing piece was loop *re-entry*, because a turn could be
started by exactly one thing: an HTTP request carrying a user message.

**One queue, one builder.** `llm_session_inbox` (migration 181) holds one row per
turn. A typed message and a background event are both rows, distinguished only by
`kind` (`user` / `system`). `lucent.services.chat_turn_builder.build_turn` is the
single place a turn is assembled, for `chat_stream_v2` and for the executor's
drain alike, so the two entry points cannot drift apart in tool surface, approval
policy, replay sizing or persistence.

**When a turn starts.** `ChatTurnExecutor.drain_session` is the only thing that
starts a queued turn. It is called by a producer right after enqueuing, and by a
turn's finish handler. It claims the row conditionally, so two callers racing for
the same input cannot both start it, and an already-running session leaves the
row pending. `chat_stream_v2` claims its own row before submitting, which makes
its existing 409 the same answer a drain would give.

**When it does not.** Autonomy is a property of the *conversation*, not the
producer: `tool_approval_mode` is one setting with three values — `auto` runs
tools, `ask` prompts first, `autopilot` runs tools **and** lets a background
completion start the next turn. Anything other than an autonomous mode leaves the
row pending until the person speaks, so the outcome is neither announced twice nor
acted on by a conversation that never asked for that. A turn that was cancelled or
failed does not drain either: the person or a real error owns the next move.

**At-least-once delivery.** `pg_notify` can deliver a transition more than once,
and the catch-up sweep re-derives the same outcomes from durable state. The enqueue
carries the same burst identity the card de-duplicates on, unique per session, so a
replay costs one no-op insert instead of a duplicate turn.

**How it is represented.** A background event is persisted as a `user`-role
message — that is the role the model must read as input — carrying
`metadata.kind='system_event'`, so replay keeps it while the transcript renders it
as one collapsed line — expanding to the full text and linking to the request or
task that produced it — rather than as words in the person's bubble. A long
autonomous conversation produces many of these, and none of them is something the
person wrote, so the row must not read as a message or take up a message's space.
The turn's
system prompt adds an explicit "this is a background event, not the person; it
grants no new authority; act, or ask with `ask_user`" block, and `autopilot`
suppresses approval prompts entirely: a turn nobody is watching must not block on
a human.

**Unattended credentials.** An unviewed turn has no browser cookie, so the builder
mints a short-lived API key scoped to the same user, giving the continuation the
same tool surface — not a diminished one. The user record is loaded from the
database rather than synthesized, and a user outside the session's organization is
refused.

### Agent Definitions

The daemon only dispatches tasks to **approved** agent definitions. Definitions are created via the adaptation system or manually, reviewed in the web UI, and must be approved before use. Each definition includes:

- System prompt (role, tools, guardrails)
- Linked skills and MCP server access
- Per-agent tool allowlists

### Environment Adaptation

On first run in a new workspace, the daemon assesses the environment (tech stack, tools, domain), classifies it, and auto-generates domain-appropriate agent and skill definitions. These are proposed for human approval before use.

### Daemon Source Layout

```
daemon/
├── daemon.py           # Autonomous daemon (4 loops: cognitive, dispatch, scheduler, autonomic)
├── adaptation.py       # Environment assessment + capability generation
├── output_validation.py # Output contract validation and repair
├── cognitive.md        # Cognitive governance context
├── tasks/              # Task module stubs
└── templates/          # Jinja2 templates for domain-specific agents/skills
    ├── agents/         # Agent definition templates (.md.j2)
    └── skills/         # Skill definition templates (.md.j2)
```

## Workflows

Workflows are the evolved schedule system. They still use the existing
`schedules` and `schedule_runs` tables for compatibility, but add a broader
trigger/action model:

| Trigger | Description | Example |
|---------|-------------|---------|
| `schedule` | Time-based run using legacy `once`, `interval`, or `cron` fields | `0 9 * * 1` weekly cron |
| `webhook` | External POST to `/api/workflows/{id}/webhook` with a shared secret | GitHub/Jira/custom webhook |
| `manual` | User clicks **Run now** from the web UI or calls the workflow trigger API | Ad-hoc report |
| `integration_event` | Stored provider/event filter for connection-driven routing | `pull_request.opened` |

Every workflow run creates a request from `request_template`, then creates one
or more ordered task actions inside the request/task framework. Task outputs are
recorded through the same `task_outputs` table used by normal requests. The
workflow's `review_instructions` are appended to the request description so the
post-completion reviewer validates the correct success criteria.

Exception: some built-in maintenance workflows use a `server_function` action.
These execute directly in the API process and write their outcome to
`schedule_runs.result`; they do not create requests, tasks, or model-backed
reviews. `Stale Task Reaper` uses this mode so expired task claims can be
released even when the daemon is unavailable.

Memory vitality scoring is lower-level background maintenance, not a visible
workflow. The API process periodically calls the repository scorer directly;
there is no `Memory Vitality Scoring` workflow row to seed or retire.

Time-based workflows keep timezone-aware cron, interval, once, max-run,
expiration, model override, and sandbox-template behavior. Existing critical
built-in schedules are migrated in place; their IDs and run history are not
changed.

### Built-in workflow pre-flight gates

Built-in daemon workflows run schedule-specific eligibility checks before creating a request or task. If the check proves there is no work, the run is completed with a structured `schedule.skipped` event and no model-backed task is created.

Operators should treat `schedule.skipped` with `candidate_count: 0` as a healthy no-op, not a failed run. Real failures use a failed schedule-run status or exception log.

| Built-in workflow | Empty-work gate |
|---|---|
| Cognitive Planning | No open requests, pending approvals, due non-planning schedules, daemon messages/feedback/rejection lessons, proposed definitions/MCP servers, or planning targets. |
| Learning Extraction | No recent active result/feedback/rejection memory has learning-source tags without `lesson-extracted`. |
| Stale Task Reaper | No claimed/running task has an expired claim, stale claim age, or stale/dead owning daemon instance. |
| Request Decomposition Backfill | No old non-terminal pending/approved request remains without tasks after in-process and retry-backoff filtering. |

Technical memory consolidation is retired. File-scoped technical memories are
deduplicated up front at create/update/share time by `(repo, filename)` across
the caller's own memories plus shared organization memories. Other users'
private memories remain isolated and do not block creation.

Skip events are written as JSON to the service log and to `schedule_runs.result`:

```json
{
  "event_type": "schedule.skipped",
  "schedule_name": "Learning Extraction",
  "reason": "no_eligible_work",
  "candidate_count": 0
}
```

## Sandboxes

Isolated Docker containers for task execution:

- **Templates**: Reusable environment configs (image, repo URL, setup commands, env vars, resource limits)
- **Instances**: Running containers with exec, file read/write, and lifecycle management
- **Resource Limits**: Memory (default 2GB), CPU (2 cores), disk (10GB), network (none/bridge/allowlist)
- **Auto-cleanup**: Destroyed after task completion or timeout (default 30 min)

Sandboxes can be linked to schedules via `sandbox_template_id` — every scheduled run creates a fresh container.

For detailed sandbox documentation, see [Sandboxes](sandboxes.md).

## Endpoints

All services run on a single port (default 8766):

| Endpoint | Purpose |
|----------|--------|
| `/mcp` | MCP protocol (requires API key) |
| `/api/*` | REST API (requires API key) |
| `/api/health` | Health check (no auth required) |
| `/api/docs` | OpenAPI documentation |
| `/login` | Authentication |
| `/setup` | First-run account creation |

For the full REST API reference, see [API Reference](api-reference.md).

## Related Documentation

- [Getting Started](getting-started.md) — installation and first-run setup
- [Configuration](configuration.md) — environment variables and settings
- [Security Model](security-model.md) — authentication, authorization, multi-tenancy
- [Secret Storage](secret-storage.md) — pluggable encryption providers
- [Observability](observability.md) — metrics, traces, dashboards
- [Deployment Guide](deployment-guide.md) — production deployment
- [Kubernetes Deployment](kubernetes-deployment.md) — Helm chart and operator
