# API Reference

Lucent exposes a REST API at `/api/*` alongside its MCP endpoint. All API routes require authentication via API key unless noted otherwise.

Interactive API docs are available at `/api/docs` (Swagger UI) and `/api/redoc` when the server is running.

## Authentication

Include your API key in every request:

```
Authorization: Bearer hs_your_api_key_here
```

API keys are created during first-run setup or via the Settings page at `/settings`. Keys prefixed with `hs_` are the only accepted format.

### Scoped Keys

Keys can be created with restricted scopes:

| Scopes | Access |
|--------|--------|
| `["read", "write"]` | Full access to all endpoints (default) |
| `["daemon-tasks"]` | Only daemon task and message endpoints |
| `["script-tool-access"]` | `/mcp` only, and only the tools the script task's `tool_access` declaration names (minus a hard deny set). Every REST route returns `403`. Minted by Lucent for a single script run; not a key users create. |

## Rate Limiting

Default: 100 requests/minute per API key (configurable via `LUCENT_RATE_LIMIT_PER_MINUTE`). Daemon-scoped keys get 300 requests/minute.

Rate limit headers are included in every response:

```
X-RateLimit-Limit: 100
X-RateLimit-Remaining: 95
X-RateLimit-Reset: 1709845260
```

A `429` response with `Retry-After` header is returned when the limit is exceeded.

## Common Response Models

**ErrorResponse** — returned on 4xx/5xx errors:

```json
{"error": "string", "detail": "string or null"}
```

**SuccessResponse** — returned on successful delete/action operations:

```json
{"success": true, "message": "string"}
```

---

## Engine & Backend Admin

Admin endpoints for the engine registry and engine backends. All require an
admin/owner role; backend endpoints are organization-scoped.

```
GET  /api/admin/engines                  # engine specs: kind, capabilities, config schema, availability
GET  /api/admin/models                   # org model list with provider/engine presentation
GET  /api/admin/backends                 # list backends (org + shared); filters: engine, provider
POST /api/admin/backends                 # create {name, engine, provider, config, secret_refs, is_enabled}
PATCH /api/admin/backends/{id}           # update name/config/secret_refs/is_enabled
DELETE /api/admin/backends/{id}          # delete
POST /api/admin/backends/{id}/secrets    # set {field, value} — value stored in the secret provider
POST /api/admin/backends/{id}/secrets/clear  # clear {field} so an env fallback applies
```

`GET /api/admin/engines` returns `items[]` with each engine's `name`,
`display_name`, `kind` (`llm_access` or `coding_agent`), `implemented` flag,
`notes`, `provider_support` (sorted provider names), `capabilities`,
`config_schema` (field list with `is_secret`), and runtime `availability`
(`available`, `detail`, `missing`). It also returns `local_providers` — the
registered local/OSS providers with the API `flavors` each exposes and the
`codex_provider_id` Codex uses for it — and `provider_engine_map`, the
controlled provider→engines map.

A backend binds one engine to one provider family (e.g. `engine=codex,
provider=ollama` for a local model). `config` holds non-secret settings (notably
`base_url`); `secret_refs` holds only secret **key names** (values live in the
secret provider). Backend creation rejects a provider the engine does not
support, using the same `supported_providers` answer as the catalog. A model's
`engine` field is its **default engine**, not a compatibility restriction; any
engine in the model provider's compatible set is valid. A task pins an engine
backend through `tasks.backend_id`, not an engine name. A pairing is valid only
when `model.provider == backend.provider`.

The MCP `list_engines` tool returns the engine/backend catalog: top-level
`provider_engine_map` and `engines[]`, where each coding engine has `engine`,
`display_name`, `available`, `supported_providers`, `model_sources`, and
`backends`. Each backend has `id`, `name`, `provider`, `provider_label`,
`provider_supported`, `enabled`, `organization_id`, `default_model`, and
`models`. Each model carries `id`, `name`, `engine`, `backend_id`, and
`supports_tools` — its own default routing binding, which may differ from the
backend listing it. Ollama models appear with `engine: "langchain"` and their
LangChain `backend_id` even when listed under a `claude_code` (or other
coding-engine) backend, so an explicit `backend_id` is required to select
another compatible engine.

`GET /api/admin/models` returns `items`, `total_count`, pagination fields, and
`provider_engine_map`. Each item adds `provider_label`, `default_engine`, and
`compatible_engines[]` (the same entry shape as `models[].engines` in
`list_available_models`, including configured `backends[]`).

### Model selection (MCP tools)

`list_available_models` is the preferred LLM selection surface. It returns:

- `default_model` and `guidance`
- `provider_engine_map` — the controlled map (`custom` is omitted)
- `models[]` — `id`, `name`, `provider`, `provider_label`, `category`,
  `model_class`, `decision_model`, `supports_tools`, `supports_vision`,
  `context_window`, `reasoning_efforts`, `notes`, `tags`, `default_engine`, and
  `engines[]`
- `execution_targets[]` — flat `{model, provider, engine, engine_display,
  backend_id, backend_name, available, default}` rows
- `recommended` / `recommendation` when `agent_type` is supplied

Each `engines[]` entry carries `engine`, `display_name`, `default`, `available`,
`availability_detail`, `kind`, and `backends[]` (`id`, `name`, `enabled`,
`default_model`). The `default` flag marks the engine model-only routing would
choose. Decision models have an empty `engines` list and no execution targets.

To assign work, pick an `available` row from `execution_targets` and pass its
`model` and `backend_id` to `create_task` (or the request-level `requested_model`
and `backend_id`). Naming a model without `backend_id` uses its `default_engine`.
Local providers (Ollama, LM Studio) need a configured backend to run on a coding
engine. A `custom` provider model always needs one: it names an
OpenAI-compatible endpoint (llama.cpp, vLLM, LiteLLM) that holds the server's
address and key, and is never offered as an execution target without it.

`POST /api/admin/backends` accepts `engine=langchain` for these endpoints:

```json
{
  "name": "llama.cpp on gpu-box",
  "engine": "langchain",
  "provider": "custom",
  "config": { "base_url": "http://gpu-box:8080", "model": "qwen2.5-coder-7b" }
}
```

The base URL is required for `custom` (and for any provider with no vendor
endpoint of its own) and is normalized to `<root>/v1/models` during discovery.
A secret key, when the server demands one, is set with
`POST /api/admin/backends/{id}/secrets` and `{"field": "api_key", "value": ...}`.
Bind a model to the endpoint by setting its `backend_id` on
`POST/PUT /api/admin/models`.

### Task kinds (MCP tool)

`list_task_kinds` is the machine-readable contract for task executors. It
returns `{version, kinds[], guidance}`. Each kind carries:

- `kind`, `display_name`, `description`, `aliases`
- `config_field`, `config_required`, `config_schema`
- `requirements` — agent definition, agent-type constant, model class/tools/auto,
  backend allowance, output-contract allowance, sandbox policy
- `examples`
- `availability` for `decision` (whether a decision-class model is available to
  the caller, and which ids)

Use it before creating a non-standard task, then pass `task_kind` and
`execution_config` to `create_task`. `agent` is the default kind;
`decision_config`/`fusion_config` remain accepted aliases. See
`docs/task-kinds-design.md` for the full lifecycle and how to add a kind.

---

## Health Check

```
GET /api/health
```

No authentication required. Returns `{"status": "healthy"}`.

---

## Memories

Base path: `/api/memories`

### Create Memory

```
POST /api/memories
```

**Request Body:**

```json
{
  "type": "experience",
  "content": "Discovered that connection pooling improves latency by 40%",
  "username": "optional-override",
  "tags": ["performance", "database"],
  "importance": 7,
  "related_memory_ids": ["uuid-1", "uuid-2"],
  "metadata": {"context": "load testing", "outcome": "positive"}
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | string | yes | `experience`, `technical`, or `goal` |
| `content` | string | yes | Main content of the memory |
| `username` | string | no | Defaults to authenticated user's display name |
| `tags` | string[] | no | Categorization tags |
| `importance` | int (1-10) | no | Default: 5 |
| `related_memory_ids` | UUID[] | no | Links to related memories |
| `metadata` | object | no | Type-specific metadata (validated per type) |

> **Note:** `individual` type memories cannot be created via API — they are auto-created with user accounts.

**Response:** `201` with the full memory object.

### Get Memory

```
GET /api/memories/{memory_id}
```

Returns the full memory object. Access is scoped to memories you own, memories granted to you directly or through a group, and memories granted to your organization.

### Update Memory

```
PATCH /api/memories/{memory_id}
```

Only the memory owner can update. All fields are optional — only provided fields are changed.
Goal metadata is protected from this generic endpoint; use the bounded milestone
endpoint below to change goal progress.

```json
{
  "content": "Updated content",
  "tags": ["new-tag"],
  "importance": 8,
  "metadata": {"updated": true}
}
```

All changes are versioned automatically.

### Update Goal Milestone

```
PATCH /api/memories/{memory_id}/milestones/{milestone_index}
```

Updates exactly one existing goal milestone. `milestone_index` is 1-based; all
other milestones and goal metadata are preserved. A `completed` transition adds
the completion timestamp and marks the overall goal completed only when every
milestone is completed or abandoned.

```json
{
  "status": "completed",
  "expected_version": 4
}
```

`expected_version` is optional but recommended to prevent overwriting a newer
goal state. The endpoint returns `409` when that version is stale.

### Delete Memory (Soft Delete)

```
DELETE /api/memories/{memory_id}
```

Soft deletes the memory. Individual memories cannot be deleted via API.

### Share Memory (Team Mode)

```
POST /api/memories/{memory_id}/share
```

Shares a memory with your organization. Only the memory owner can share.

### Unshare Memory (Team Mode)

```
POST /api/memories/{memory_id}/unshare
```

Removes a memory from organization sharing.

### Manage Memory Access

Memory owners and unscoped organization admins or owners can grant read access.
The owner always retains access; grants never transfer ownership or update permission.

```
GET /api/memories/{memory_id}/access
POST /api/memories/{memory_id}/access
POST /api/memories/{memory_id}/access/revoke
```

`GET` returns the configured grants. To grant access, use one of these request bodies:

```json
{"grantee_type": "organization"}
```

```json
{"grantee_type": "user", "grantee_id": "user-uuid"}
```

```json
{"grantee_type": "group", "grantee_id": "group-uuid"}
```

Use the same body with `/access/revoke` to remove one grant. User and group
recipients must belong to the memory's organization. The legacy `/share` and
`/unshare` routes remain compatible aliases for adding or removing the
organization grant; the `shared` response field indicates only that
organization-wide grant, not targeted user or group grants.

---

## Tags

Base path: `/api/memories/tags`

### List Tags

```
GET /api/memories/tags/list?username=alice&type=technical&limit=50
```

Returns all tags with usage counts. All parameters are optional.

**Response:**

```json
{
  "tags": [{"tag": "python", "count": 12}, {"tag": "api-design", "count": 8}],
  "total_count": 2
}
```

### Suggest Tags

```
GET /api/memories/tags/suggest?query=pyth&limit=10
```

Fuzzy-matches existing tags against a query string. Useful for autocomplete.

**Response:**

```json
{
  "suggestions": [{"tag": "python", "count": 12, "similarity": 0.85}],
  "query": "pyth"
}
```

---

## Search

Base path: `/api/search`

### Search Memories

```
POST /api/search
```

Hybrid lexical + semantic relevance search over content and tags. All fields are optional — omit `query` to browse/filter.

```json
{
  "query": "database optimization",
  "type": "technical",
  "tags": ["performance"],
  "importance_min": 5,
  "importance_max": 10,
  "created_after": "2026-01-01T00:00:00Z",
  "created_before": "2026-12-31T23:59:59Z",
  "offset": 0,
  "limit": 20,
  "include_archived": false
}
```

A `GET` version with query parameters is also available:

```
GET /api/search?query=database+optimization&type=technical&limit=20
```

**Response:**

```json
{
  "memories": [
    {
      "id": "uuid",
      "username": "alice",
      "type": "technical",
      "content": "...",
      "content_truncated": false,
      "tags": ["performance"],
      "importance": 7,
      "similarity_score": 0.82,
      "created_at": "2026-01-15T10:30:00Z",
      "updated_at": "2026-01-15T10:30:00Z",
      "..."
    }
  ],
  "total_count": 1,
  "offset": 0,
  "limit": 20,
  "has_more": false
}
```

`similarity_score` is the engine's relevance score. The lexical component is full-text `ts_rank_cd` plus an all-terms bonus, `pg_trgm` `word_similarity` over content/tags, and an exact-substring bonus, gated by a term-coverage floor and an absolute 0.30 floor. When `LUCENT_SEARCH_VECTOR_ENABLED` is on and the encoder is available, the score is the composite `0.70 × lexical + 0.30 × cosine similarity`; rows with a NULL embedding or a vector from a different model keep their lexical score unchanged, so an un-backfilled corpus degrades to lexical ranking rather than failing. A current-model cosine similarity of 0.55 or more can also admit a paraphrase-only hit.

`include_archived` (default `false`) excludes `lifecycle_stage` values `archived` and `forgotten` **only** when `LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED` is on. With the flag off — the shipped default — the field is accepted but has no effect on the query.

### Search Full

```
POST /api/search/full
```

The same retrieval engine as `/api/search`, with a required `query` and a smaller filter set: `username`, `type`, `importance_min`/`importance_max`, `offset`, `limit`, and `include_archived`. The shared request model also accepts `tags` and `created_after`/`created_before`, but this endpoint does not apply them. (`memory_ids` is a repository-level filter, not part of the HTTP request model.) It is not a broader field set — `metadata` is not searched by either endpoint.

Same request/response format as `/api/search`.

---

## Export & Import

Base path: `/api/memories/export`

### Export Memories

```
GET /api/memories/export?type=technical&format=json
```

| Parameter | Description |
|-----------|-------------|
| `type` | Filter by memory type |
| `tags` | Filter by tags (any match) |
| `importance_min` / `importance_max` | Filter by importance range |
| `created_after` / `created_before` | Filter by date range |
| `format` | `json` (default) or `jsonl` (streaming) |

The `jsonl` format streams one JSON object per line — first line is metadata, subsequent lines are memories.

### Import Memories

```
POST /api/memories/export/import
```

```json
{
  "memories": [
    {
      "type": "technical",
      "content": "Memory content",
      "tags": ["imported"],
      "importance": 5,
      "metadata": {}
    }
  ]
}
```

Deduplicates by content hash — memories with identical content, type, and username are skipped. All imported memories are owned by the authenticated user.

**Response:**

```json
{
  "imported": 5,
  "skipped": 2,
  "errors": [],
  "total": 7
}
```

---

## Requests & Tasks

Base path: `/api/requests`

The request/task system provides structured work tracking with full event timelines.

### Create Request

```
POST /api/requests
```

```json
{
  "title": "Audit authentication module",
  "description": "Review for timing attacks and session fixation",
  "source": "user"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `title` | string | yes | Short description of the work |
| `description` | string | no | Detailed instructions |
| `source` | string | no | `user` (default), `cognitive`, `api`, `daemon`, `schedule` |
| `dependency_policy` | string | no | `strict` (default) or `permissive` — controls whether later tasks are blocked when a predecessor fails |
| `backend_id` | string | no | Coding-engine backend pin for every normal task created from this request. Request-level pins are authoritative over a task's `backend_id`; decision-step tasks ignore them. For a local-provider backend (Ollama / LM Studio), `requested_model` is required unless the backend config carries a `model`. |
| `requested_model` | string | no | Model every normal task created from this request runs. Authoritative over a task's `model` field; decision-step tasks ignore it. Required when `backend_id` names a local-provider backend without `config.model`; there is no safe cloud fallback for a local engine. |

### List Requests

```
GET /api/requests?status=pending&source=user&limit=20&offset=0
```

### Get Request Details

```
GET /api/requests/{request_id}
```

Returns the request with all tasks and their event timelines.

### Active Work

```
GET /api/requests/active
```

Returns non-completed requests with task status summaries (counts by status). Used by the daemon to understand what's already being worked on.

### Request Summary

```
GET /api/requests/summary
```

Returns aggregate stats for active requests.

### Recent Events

```
GET /api/requests/events?limit=50
```

Returns recent task events across all requests.

### Update Request Status

```
PATCH /api/requests/{request_id}/status
```

```json
{
  "status": "in_progress"
}
```

Valid statuses: `pending`, `planned`, `in_progress`, `review`, `needs_rework`, `completed`, `failed`, `cancelled`.

### Request Review

When `LUCENT_REQUIRE_APPROVAL=true`, completed requests transition to `review` status instead of `completed`. Admins can then approve or reject them.

#### List Requests in Review

```
GET /api/requests/review?limit=50&offset=0
```

Returns requests with status `review` or `needs_rework`.

#### Approve or Reject a Request

Approvals and rejections are recorded as first-class reviews; use
[`POST /api/reviews`](#reviews) with `status: "approved"` or `"rejected"`.

The former `POST /api/requests/{request_id}/review/approve` and
`POST /api/requests/{request_id}/review/reject` endpoints have been removed.

### Create Task (under a Request)

```
POST /api/requests/{request_id}/tasks
```

```json
{
  "title": "Security review",
  "description": "Check auth.py for timing attacks",
  "agent_type": "code",
  "model": "enabled-model-id",
  "sandbox_template_id": "uuid-of-template",
  "output_contract": {
    "json_schema": {
      "type": "object",
      "properties": {
        "vulnerabilities": {"type": "array"},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high", "critical"]}
      },
      "required": ["vulnerabilities", "risk_level"]
    },
    "on_failure": "retry_then_fallback",
    "max_retries": 2
  }
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `title` | string | yes | Task name (1–256 chars) |
| `description` | string | no | Instructions for the agent |
| `agent_type` | string | no | Agent definition name. Defaults to `None` on REST (the server then applies its normal default); the MCP `create_task` tool defaults to `code`. Must resolve to an active definition accessible to the request owner. |
| `agent_definition_id` | UUID | no | Explicit approved agent definition; takes precedence over `agent_type`. |
| `model` | string | no | LLM model override. Omit to let the daemon select a default. |
| `reasoning_effort` | string | no | Reasoning/thinking level. Requires `model` and must be one of that model's allowed values. |
| `sequence_order` | int | no | Execution order (0-based, lower runs first) |
| `parent_task_id` | UUID | no | Parent task ID for sub-tasks |
| `sandbox_template_id` | UUID | no | Sandbox template for isolated execution |
| `sandbox_config` | object | no | Inline sandbox configuration (template takes precedence). REST only — the MCP planner rejects it and requires an approved template plus `sandbox_overrides`. |
| `sandbox_overrides` | object | no | MCP planner only. Overrides on top of the template: `repo_url`, `branch`, `timeout_seconds`, `output_mode`, `commit_approved`, `reuse_within_request`. |
| `output_contract` | object | no | JSON Schema validation for task results (see below) |
| `task_kind` | string | no | Registered executor kind from `list_task_kinds()`: `agent` (default), `decision`, `fusion`. Inferred from the legacy config fields when omitted. |
| `execution_config` | object | no | Generic per-kind config. For `decision`/`fusion` it is equivalent to `decision_config`/`fusion_config`; using both forms together is rejected. See `docs/task-kinds-design.md`. |
| `decision_config` | object | no | System One decision payload (legacy alias for `task_kind: "decision"` + `execution_config`). Requires `agent_type: "decision-step"`; cannot be combined with `output_contract`. |
| `fusion_config` | object | no | Best-of-N/synthesis payload (legacy alias for `task_kind: "fusion"` + `execution_config`). Requires a chat agent type; cannot be combined with `decision_config` or a decision-step task. |
| `backend_id` | string | no | Coding-engine backend pin. Inherited from the request when omitted. |

#### Decision Steps

A task with `agent_type: "decision-step"` runs exactly one System One decision
call — no chat session, engine, sandbox, or backend. Discover decision-class
models with `list_available_models(category="decision")` and choose an entry
from its `decision_models` list.

- Name the model once: either `model` or `decision_config.model`. If both are
  omitted, the daemon selects an available decision-class model at dispatch.
  `model: "auto"` is not valid for decision steps.
- `decision_config.questions` is required (1–64 entries). Each question has
  `name`, `type` (`noul`, `choice`, or `score`), `instructions`, and, for
  choice/score, `criteria`.
- Optional `state` supplies named text fields; the executor also includes the
  parent request and completed sibling task results.
- Optional `threshold_policy`:
  `{"questions": {"<name>": {"min": 0.0-1.0}}, "on_fail": "fail_task" | "needs_review"}`.
- `backend_id`, `output_contract`, and `fusion_config` are not valid with a
  decision step.

```json
{
  "title": "Decide whether the release is ready",
  "agent_type": "decision-step",
  "model": "nimble:latest",
  "decision_config": {
    "questions": [
      {"name": "ready", "type": "noul",
       "instructions": "The release evidence shows every blocking check passes."}
    ],
    "state": {"release": "2026.10"},
    "threshold_policy": {
      "questions": {"ready": {"min": 0.8}},
      "on_fail": "needs_review"
    }
  }
}
```

#### Output Contracts

Output contracts let you require structured results from tasks. The daemon validates agent output against a JSON Schema before completing the task.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `json_schema` | object | yes | JSON Schema that the task result must validate against |
| `on_failure` | string | no | `fail`, `fallback` (default), or `retry_then_fallback` |
| `max_retries` | int | no | Max repair attempts when using retry modes (default: 1) |

**Failure modes:**

- `fail` — Task fails if output doesn't match the schema
- `fallback` — Task completes with unstructured result and `validation_status: "fallback_used"`
- `retry_then_fallback` — Attempts to repair the output up to `max_retries` times, then falls back

**Result fields** added to the completion payload:

| Field | Description |
|-------|-------------|
| `result_structured` | Parsed JSON matching the schema (when valid) |
| `result_summary` | Human-readable summary |
| `validation_status` | `valid`, `invalid`, `fallback_used`, `repair_succeeded`, `extraction_failed`, `not_applicable` |
| `validation_errors` | Array of validation error messages (when invalid) |

### Task Queue (Pending Tasks)

```
GET /api/requests/queue/pending
```

Returns tasks with `status = 'pending'`, ordered by sequence order and creation time.

### Queue Management

```
POST /api/requests/queue/release-stale?stale_minutes=30
```

Releases tasks claimed longer than `stale_minutes` without a heartbeat. Returns `{"released": count}`.

```
POST /api/requests/queue/reconcile
```

Reconciles parent request statuses based on their task states. Returns `{"reconciled": count}`.

### Task Lifecycle

```
POST /api/requests/tasks/{task_id}/claim
POST /api/requests/tasks/{task_id}/start
POST /api/requests/tasks/{task_id}/complete
POST /api/requests/tasks/{task_id}/fail
POST /api/requests/tasks/{task_id}/release
POST /api/requests/tasks/{task_id}/retry
POST /api/requests/tasks/{task_id}/retry-with-feedback
POST /api/requests/tasks/{task_id}/model
```

**Claim** — Body: `{"instance_id": "my-daemon-instance"}`. Locks the task for processing.

**Start** — Marks the task as actively running.

**Complete** — Body: `{"result": "...", "result_structured": {...}}`. Marks as done.

Completion may also include `outputs`, a list of user-facing deliverables:

```json
{
  "result": "Opened a pull request and sent a summary email.",
  "outputs": [
    {
      "title": "Implementation PR",
      "url": "https://github.com/kahinton/lucent/pull/123",
      "is_primary": true
    },
    {
      "output_type": "email",
      "provider": "gmail",
      "title": "Summary email",
      "external_id": "message-id-abc123"
    }
  ]
}
```

Structured results can also expose `outputs` or `artifacts` arrays; validated
task completion extracts those into the same artifact table. As a reliability
backstop, Lucent also auto-extracts openable URLs from the plain text `result`
and records them as outputs when the agent forgot to provide structured
artifacts. Explicit outputs win when the same URL appears in both places.

**Fail** — Body: `{"error": "..."}`. Marks as failed.

**Release** — Releases a claimed task back to pending.

**Retry** — Resets a failed task to pending for re-execution.

**Retry with feedback** — Body: `{"feedback": "..."}`. Retries with additional context from review.

**Model** — Body: `{"model": "claude-sonnet-4.5", "reasoning_effort": "high"}`. Updates the model and optional reasoning effort assigned to a task.

### Task Events

```
POST /api/requests/tasks/{task_id}/events
GET /api/requests/tasks/{task_id}/events
```

```json
{
  "event_type": "sandbox_created",
  "detail": "Sandbox abc123 created for task",
  "metadata": {"sandbox_id": "abc123"}
}
```

Events are appended to the task timeline and visible on the Activity page.

### Task Outputs

```
POST /api/requests/tasks/{task_id}/outputs
```

Records a deliverable after or during task execution. These outputs are shown
prominently on the request detail page and grouped back to the producing task.
Request review tasks verify that deliverables mentioned in task results are
listed here; reviewers can call `record_task_output` for missing artifacts when
they have enough information, or request rework when they do not.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `title` | string | yes | Human-readable label |
| `output_type` | string | no | `link`, `github_issue`, `github_pr`, `email`, `document`, `file`, `memory`, `deployment`, `artifact`, `other` |
| `provider` | string | no | Integration/source name such as `github`, `gmail`, `google_docs` |
| `url` | string | no | Openable URL; GitHub issue/PR and document URLs are auto-classified |
| `external_id` | string | no | Provider-native ID when there is no URL, or as additional identity |
| `description` | string | no | Short explanation |
| `mime_type` | string | no | MIME type for file/document artifacts |
| `metadata` | object | no | Integration-specific metadata |
| `is_primary` | boolean | no | Marks the output as a primary request deliverable |

At least one of `url`, `external_id`, or `output_type: "other"` is required.

### User Files

Base path: `/api/files`

User files are durable, private artifacts whose metadata is stored in
PostgreSQL and whose content is stored by a configurable provider. All list,
metadata, content, revision, and delete operations are scoped to the
current/effective user and return `404` for files owned by another user.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/files` | Store UTF-8 or base64-encoded content |
| `GET` | `/api/files?limit=50&offset=0` | List files owned by the current user |
| `GET` | `/api/files/{file_id}` | Get provider-independent file metadata |
| `PATCH` | `/api/files/{file_id}` | Replace content and create an immutable revision |
| `GET` | `/api/files/{file_id}/revisions` | List revision metadata and source context |
| `GET` | `/api/files/{file_id}/revisions/{revision_number}/content` | Download one historical revision |
| `GET` | `/api/files/{file_id}/content` | Read or download file content |
| `DELETE` | `/api/files/{file_id}` | Soft-delete metadata and remove provider content |

```json
{
  "filename": "report.md",
  "display_name": "Final report",
  "content": "# Final report\n",
  "content_encoding": "utf-8",
  "task_id": "optional-task-uuid",
  "is_primary": true
}
```

Update content with:

```json
{
  "content": "# Revised report\n",
  "content_encoding": "utf-8",
  "change_summary": "Incorporated reviewer feedback"
}
```

Set `content_encoding` to `base64` for binary content. When `task_id` is set,
Lucent verifies that the effective user owns the task's request and
automatically creates a `file` task output pointing to `/files/{file_id}`.
Each create and update stores a separate immutable content snapshot. Revision
metadata includes its chat session, request, and task provenance when those
trusted execution contexts are available; the Files UI links back to that
source context.

Agents use `store_user_file`, `edit_user_file`, `list_user_files`, and
`read_user_file`. `edit_user_file` replaces the current content, accepts an
optional `change_summary`, and preserves previous content in revision history.
In task context, `store_user_file` defaults to the current task. Its returned ID
can be attached to a handoff with `reference_type: "user_file"`.

### Token Usage

```
GET /api/usage/tokens
```

Returns usage recorded directly from the model provider, grouped by model and
engine. Lucent does not estimate tokens from stored prompts or responses.

| Query parameter | Type | Description |
|-----------------|------|-------------|
| `starts_at` | ISO 8601 datetime | Optional inclusive lower bound for recorded usage |
| `ends_at` | ISO 8601 datetime | Optional exclusive upper bound; must be after `starts_at` |
| `organization_wide` | boolean | `false` by default; requires `admin`, `owner`, or `hyperadmin` when `true` |

The default response is scoped to the authenticated user. Authorized
organization-wide requests additionally include rows grouped by user, model,
and engine. Responses include input, provider-reported uncached input,
cached-read, cached-write, output, and reasoning token categories plus
provider-call counts; no prompt, response, or raw provider event content is
returned.

Prompt-cache reads are recorded per provider:

| Provider | Source field | Notes |
|----------|--------------|-------|
| Ollama | `prompt_eval_cached_count` | Lucent reopens the Ollama client's response models so this metric survives into `response_metadata`; without it every local-model call is ledgered as fully uncached |
| Anthropic | `cache_read_input_tokens` / `cache_creation_input_tokens` | Provider-reported directly |
| OpenAI | `prompt_tokens_details.cached_tokens` | Provider-reported directly |
| Copilot | `cachedInput` | Provider-reported directly |

`cache_read_tokens` is always counted *within* `input_tokens`; uncached input is
derived as `input_tokens - cache_read_tokens` (clamped at zero).

### Task Memory Links

```
POST /api/requests/tasks/{task_id}/memories
GET /api/requests/tasks/{task_id}/memories
```

Link memories to tasks for lineage tracking. POST body: `{"memory_id": "uuid", "relation": "created"}`. Relations: `created`, `read`, `updated`.

---

## Handoffs

Base path: `/api/handoffs`

Handoffs are proactive Lucent-to-user interaction threads. Daemon, workflow,
task, request, integration, system, and human producers can use them to send an
update, ask for clarification, request a decision, or deliver workflow output
without losing lineage to the originating request, task, workflow, schedule run,
LLM session, memory, or URL.

### Create Handoff

```
POST /api/handoffs
```

Creation is intended for daemon/workflow producers. The caller must be an
admin/owner, the daemon service user, or an API key with `daemon-tasks` scope.

```json
{
  "title": "Need deployment target",
  "body": "The workflow is ready to continue but needs the target environment.",
  "source": "workflow",
  "interaction_type": "clarification",
  "requires_response": true,
  "response_prompt": "Which environment should this deploy to?",
  "dedupe_key": "deploy-target:request-uuid",
  "references": [
    {
      "reference_type": "request",
      "reference_id": "request-uuid",
      "label": "Deployment request",
      "url": "/activity/request-uuid"
    }
  ]
}
```

Supported `interaction_type` values are `message`, `clarification`, `review`,
`decision`, `workflow_output`, and `handoff`. Supported `reference_type` values
are `request`, `task`, `task_output`, `user_file`, `memory`, `workflow`,
`schedule_run`, `llm_session`, `url`, and `other`.

### Handoff List, Thread, and Actions

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/handoffs?status=responded&include_resolved=false&limit=25&offset=0` | List handoffs visible to the current/effective user |
| `GET` | `/api/handoffs/attention-count` | Count open/waiting/responded handoffs needing attention |
| `GET` | `/api/handoffs/{interaction_id}` | Get one handoff with messages and references |
| `POST` | `/api/handoffs/{interaction_id}/reply` | Add a user reply: `{"body": "..."}` |
| `POST` | `/api/handoffs/{interaction_id}/resolve` | Resolve after the response has been processed |
| `POST` | `/api/handoffs/{interaction_id}/dismiss` | Dismiss without marking as processed |

MCP tools mirror the daemon-facing workflow: `send_handoff`, `list_handoffs`,
`get_handoff`, and `resolve_handoff`.

A Handoff is also a Lucent-initiated conversation. Opening one resolves (or
creates) the embedded `llm_session` carrying `metadata.interaction_id`, and the
web UI renders it with the same transcript and composer as `/chat`. Both turns
of that conversation are mirrored into the Handoff thread — user messages and
Lucent's replies — tagged `metadata.source: "llm_session"`. A mirrored reply is a
continuation, so it updates `updated_at` without re-arming `requires_response`.

---

## Workflows and Schedules

Base paths:

- New workflow API: `/api/workflows`
- Compatibility schedule API: `/api/schedules`

Workflows are stored in the existing `schedules` table so critical built-in
daemon schedules keep their IDs, run history, and scheduler behavior. A
workflow adds `trigger_type`, `request_template`, ordered `actions`, and
`review_instructions` on top of the legacy schedule fields.

### Create Workflow

```
POST /api/workflows
```

```json
{
  "title": "Weekly dependency review",
  "description": "Scan project dependencies and report actionable updates",
  "trigger_type": "schedule",
  "schedule_type": "cron",
  "cron_expression": "0 9 * * 1",
  "timezone": "US/Eastern",
  "request_template": {
    "title_prefix": "[Scheduled]",
    "title": "{workflow_title}",
    "description": "Run {workflow_title} and record durable outputs.",
    "dependency_policy": "strict"
  },
  "actions": [
    {
      "action_type": "task",
      "title": "Audit dependency changes",
      "description": "Check outdated packages and create a concise report.",
      "agent_type": "code",
      "sequence_order": 0
    }
  ],
  "review_instructions": "Do not approve unless the report is recorded as a task output."
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `title` | string | yes | Workflow name |
| `trigger_type` | string | no | `schedule`, `manual`, `webhook`, or `integration_event` |
| `schedule_type` | string | schedule only | `once`, `interval`, or `cron` for time-based workflows |
| `cron_expression` | string | cron only | 5-field cron (min hour dom month dow) |
| `interval_seconds` | int | interval only | Repeat interval (minimum 60) |
| `timezone` | string | no | IANA timezone (default: `UTC`) |
| `request_template` | object | no | Request title/description/dependency template per run |
| `actions` | array | no | Ordered action templates. Empty creates one legacy-style task. |
| `review_instructions` | string | no | Reviewer checklist appended to generated request descriptions |
| `webhook_secret` | string | webhook only | Shared secret; Lucent stores only its hash |
| `max_runs` | int | schedule only | Stop after N scheduled runs (≥ 1) |
| `expires_at` | datetime | schedule only | Schedule expiration time |

Task action objects support `agent_type`, `agent_definition_id`, `model`,
`reasoning_effort`, `sandbox_template_id`, `sandbox_config`, `output_contract`,
`decision_config`, `fusion_config`, and the compatibility alias `output_schema`.
Workflows do not support a `backend_id` pin; task actions run through the normal
backend resolution.

`user_interaction` action objects create Handoffs instead of daemon tasks. They
support `interaction_type`, `requires_response`, `response_prompt`, `metadata`,
`references`, and `dedupe_key`. When `requires_response` is true, the workflow
creates a clarification-style thread that remains visible in Handoffs until the
user responds and the daemon processes the answer.

Built-in maintenance workflows may use `action_type: "server_function"` instead
of `action_type: "task"`. These run inside Lucent itself, do not dispatch an
agent, and record their result directly on `schedule_runs.result` without
creating a request.

### Webhook Workflow

```
POST /api/workflows/{workflow_id}/webhook
```

Webhook workflow calls are unauthenticated by API key/session. The workflow's
shared secret is the authentication mechanism. Send it in one of these places:

- `X-Lucent-Workflow-Token: <secret>`
- `Authorization: Bearer <secret>`
- `?token=<secret>`

Example:

```bash
curl -X POST \
  -H 'Content-Type: application/json' \
  -H 'X-Lucent-Workflow-Token: your-secret' \
  -H 'X-Event-Type: issue.opened' \
  -d '{"number": 123, "action": "opened"}' \
  https://your-lucent-host/api/workflows/{workflow_id}/webhook
```

The payload and non-sensitive headers are appended to the generated request and
task descriptions as trigger context. Webhook workflows are not returned by the
daemon's due-schedule polling endpoint.

### Workflow List, Summary, Details, and Trigger

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/workflows?status=active&enabled=true&trigger_type=webhook` | List workflows |
| `GET` | `/api/workflows/summary` | Aggregate workflow counts by status and trigger type |
| `GET` | `/api/workflows/{workflow_id}` | Workflow detail with run history |
| `POST` | `/api/workflows/{workflow_id}/trigger?force=true` | Manual run; records a run without advancing time schedule state |

### Compatibility Schedule API

The legacy `/api/schedules` endpoints remain available for built-ins and older
clients. They now create/read the same workflow-capable rows.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/schedules` | Create a legacy schedule or workflow-capable schedule row |
| `GET` | `/api/schedules?status=active&enabled=true` | List schedule rows |
| `GET` | `/api/schedules/summary` | Aggregate schedule/workflow stats |
| `GET` | `/api/schedules/due` | Time-based workflows due for daemon polling |
| `GET` | `/api/schedules/{schedule_id}` | Schedule/workflow detail with run history |
| `PUT` | `/api/schedules/{schedule_id}` | Update schedule/workflow fields |
| `POST` | `/api/schedules/{schedule_id}/toggle` | Enable or disable a workflow |
| `POST` | `/api/schedules/{schedule_id}/trigger?force=false` | Time-based trigger path with due-time guard |
| `GET` | `/api/schedules/{schedule_id}/runs` | Run history |
| `DELETE` | `/api/schedules/{schedule_id}` | Delete non-system workflow |

`GET /api/schedules/due` returns only rows with `trigger_type = 'schedule'`,
`next_run_at <= now()`, `status = 'active'`, and `enabled = true`.

Built-in daemon schedules may return a healthy no-op when their pre-flight
eligibility check finds no candidates:

```json
{
  "skipped": true,
  "event": {
    "event_type": "schedule.skipped",
    "schedule_name": "Learning Extraction",
    "reason": "no_eligible_work",
    "candidate_count": 0
  }
}
```

This is distinct from a failed run: no request or task is created, and the skip event is stored in `schedule_runs.result`.

`Memory Consolidation` is retired. Technical memory duplicate prevention now
happens during memory create/update/share operations: file-scoped technical
memories with the same `(repo, filename)` are rejected when an existing memory
is already owned by the caller or shared in the caller's organization.

---

## Agent Definitions

Base path: `/api/definitions`

### Agents

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/agents` | Create an agent definition (status: `proposed`) |
| `GET` | `/agents` | List agents (filter by `?status=active`) |
| `GET` | `/agents/{id}` | Get agent with linked skills, tools, external providers, and hooks |
| `PATCH` | `/agents/{id}` | Update an agent definition |
| `DELETE` | `/agents/{id}` | Delete an agent definition |
| `POST` | `/agents/{id}/approve` | Approve a proposed agent |
| `POST` | `/agents/{id}/reject` | Reject a proposed agent |

### Skills

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/skills` | Create a skill definition |
| `GET` | `/skills` | List skills |
| `GET` | `/skills/{id}` | Get skill details |
| `DELETE` | `/skills/{id}` | Delete a skill |
| `POST` | `/skills/{id}/approve` | Approve a proposed skill |
| `POST` | `/skills/{id}/reject` | Reject a proposed skill |

### MCP Servers

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/mcp-servers` | Register an MCP server |
| `GET` | `/mcp-servers` | List MCP servers |
| `PATCH` | `/mcp-servers/{id}` | Update an MCP server |
| `POST` | `/mcp-servers/{id}/approve` | Approve a proposed MCP server |
| `POST` | `/mcp-servers/{id}/reject` | Reject a proposed MCP server |
| `GET` | `/mcp-servers/{id}/tools` | Discover available tools (`?refresh=true` to force rediscovery) |

### Hooks

Hooks are approved agent middleware. They observe approved runtime events and can
inject additional context, block tool/model execution, or rewrite tool args/results
depending on the hook decision. Supported actions are `memory_lookup`,
`static_context`, and `command`; supported trigger events are
`before_model_call`, `after_model_call`, `before_tool_call`, `after_tool_call`,
and legacy `tool_call` (an alias for `before_tool_call`).

`command` hooks run a configured shell command or script out-of-process with
timeout/output limits. Lucent passes the hook event as JSON on stdin, including
`event`, `tool_name`, `arguments`, `tool_result`, `messages`, `model_text`, and
extracted `file_refs` when available. Command hooks can set `config.command` to a
shell string or argv list; if omitted, hook `content` is treated as the shell
script body. Useful config keys include `tool_names`, `require_file_reference`,
`timeout_seconds`, `max_output_chars`, `env`, `cwd`, and `pass_input`.

Command stdout can be plain text, which is injected as context, or a JSON decision:

```json
{"action": "inject", "context": "extra model-visible context"}
{"action": "block", "message": "do not run this tool"}
{"action": "replace_args", "arguments": {"filePath": "safe/path.py"}}
{"action": "replace_result", "result": "sanitized tool result"}
{"action": "allow"}
```

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/hooks` | Create a hook definition (status: `proposed`) |
| `GET` | `/hooks` | List hooks (filter by `?status=active`) |
| `GET` | `/hooks/{id}` | Get hook details |
| `PATCH` | `/hooks/{id}` | Update a hook definition |
| `DELETE` | `/hooks/{id}` | Delete a hook definition |
| `POST` | `/hooks/{id}/approve` | Approve a proposed hook |
| `POST` | `/hooks/{id}/reject` | Reject a proposed hook |

### Proposals

```
GET /api/definitions/proposals
```

Returns all pending proposals (agents, skills, custom tools, external providers, and hooks awaiting approval) in a single response.

### Agent Access Grants

Grant or revoke skills, custom tools, external providers, and hooks for agent definitions:

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/agents/{id}/skills` | Grant a skill to an agent (body: `{"target_id": "skill-uuid"}`) |
| `DELETE` | `/agents/{id}/skills/{skill_id}` | Revoke a skill from an agent |
| `POST` | `/agents/{id}/mcp-servers` | Grant an MCP server (body: `{"target_id": "server-uuid"}`) |
| `DELETE` | `/agents/{id}/mcp-servers/{server_id}` | Revoke an MCP server from an agent |
| `POST` | `/agents/{id}/hooks` | Grant a hook (body: `{"target_id": "hook-uuid"}`) |
| `DELETE` | `/agents/{id}/hooks/{hook_id}` | Revoke a hook from an agent |

---

## Secrets

Base path: `/api/secrets`

The secrets API provides secure storage for sensitive values (API keys, tokens, passwords). Secret values are encrypted at rest and access-controlled via ownership. All secret operations are audit-logged.

### Create Secret

```
POST /api/secrets
```

**Request Body:**

```json
{
  "key": "my-api-key",
  "value": "sk_live_abc123...",
  "owner_group_id": "optional-group-uuid"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | string | yes | Secret key name (1–256 chars) |
| `value` | string | yes | Secret value (never returned after creation) |
| `owner_group_id` | string | no | Group to own the secret (defaults to current user) |

**Response:** `201`

```json
{
  "key": "my-api-key",
  "owner_user_id": "uuid",
  "owner_group_id": null,
  "created_at": null,
  "updated_at": null
}
```

### List Secrets

```
GET /api/secrets?owner_group_id=optional-group-uuid
```

Lists secret key names for the current user or a specified group. **Values are never included.**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `owner_group_id` | string | no | List secrets owned by this group instead of the current user |

**Response:** `200`

```json
{
  "keys": [
    {
      "key": "my-api-key",
      "owner_user_id": "uuid",
      "owner_group_id": null,
      "created_at": "2026-03-15T10:00:00Z",
      "updated_at": "2026-03-15T10:00:00Z"
    }
  ]
}
```

### Get Secret Value

```
GET /api/secrets/{key}?owner_group_id=optional-group-uuid
```

Retrieves the decrypted value of a secret. Requires ACL access permission on the secret. Every read is audit-logged.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `key` | path | yes | Secret key name |
| `owner_group_id` | query | no | Scope to a group-owned secret |

**Response:** `200`

```json
{
  "key": "my-api-key",
  "value": "sk_live_abc123..."
}
```

**Errors:** `403` if ACL denies access, `404` if the secret does not exist.

### Delete Secret

```
DELETE /api/secrets/{key}?owner_group_id=optional-group-uuid
```

Deletes a secret. Requires ACL modify permission on the secret.

**Response:** `200`

```json
{
  "deleted": true,
  "key": "my-api-key"
}
```

**Errors:** `403` if ACL denies modify, `404` if the secret does not exist.

### Migrate Plaintext Configs

```
POST /api/secrets/migrate-plaintext-configs
```

Scans MCP server configs, sandbox templates, managed tools, and integrations for plaintext sensitive values (tokens, passwords, API keys) and migrates them to encrypted secret storage. Original values are replaced with `secret://` references. It also removes `git_credentials` and redacts all environment values in historical sandbox runtime records.

**Requires:** admin role or higher.

**Response:** `200`

```json
{
  "migrated_mcp_env_vars": 3,
  "migrated_sandbox_env_vars": 1,
  "migrated_managed_tool_env_vars": 1,
  "migrated_integration_values": 2,
  "redacted_sandbox_runtime_configs": 4
}
```

---

## Legacy Daemon Endpoints

> **Note:** These endpoints are from the earlier daemon task system and are still functional but superseded by the Request/Task API above.

## Integrations

See the full [Integrations API Reference](integrations-api-reference.md) for detailed request/response schemas.

Base paths: `/integrations/webhook/*` (webhooks), `/api/v1/integrations` (admin CRUD, linking)

### Webhooks

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/integrations/webhook/{provider}` | Signature | Receive platform webhook (Slack, Discord) |

### Admin (admin+ role)

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/v1/integrations` | Create integration |
| `GET` | `/api/v1/integrations` | List integrations |
| `GET` | `/api/v1/integrations/{id}` | Get integration |
| `PATCH` | `/api/v1/integrations/{id}` | Update integration (config, channels, status) |
| `DELETE` | `/api/v1/integrations/{id}` | Soft-delete integration |
| `GET` | `/api/v1/integrations/links` | List user links |
| `POST` | `/api/v1/integrations/links` | Admin-create user link |
| `DELETE` | `/api/v1/integrations/links/{id}` | Revoke user link |

### Pairing (any authenticated user)

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/v1/integrations/link` | Generate pairing code |
| `POST` | `/api/v1/integrations/verify` | Verify pairing code and activate link |

---

## Legacy Daemon Endpoints

> **Note:** These endpoints are from the earlier daemon task system and are still functional but superseded by the Request/Task API above.

Base path: `/api/daemon`

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/tasks` | Create a legacy daemon task |
| `GET` | `/tasks` | List legacy tasks |
| `GET` | `/tasks/{id}` | Get a legacy task |
| `GET` | `/tasks/{id}/result` | Poll for task result |
| `DELETE` | `/tasks/{id}` | Cancel a pending task |
| `GET` | `/messages` | List daemon messages |
| `POST` | `/messages` | Send a message to the daemon |
| `POST` | `/messages/{id}/acknowledge` | Acknowledge a message |

---

## Groups

Base path: `/api/groups`

Groups enable shared ownership of resources (agents, skills, MCP servers, secrets) and team-based access control. Groups are scoped to an organization — all group operations require the user to belong to one.

### Create Group

```
POST /api/groups
```

**Requires:** `USERS_MANAGE` permission (admin+ role).

**Request Body:**

```json
{
  "name": "platform-team",
  "description": "Core platform engineering team"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | yes | Group name (1–128 chars, unique within org) |
| `description` | string | no | Group description |

**Response:** `201`

```json
{
  "id": "uuid",
  "name": "platform-team",
  "description": "Core platform engineering team",
  "org_id": "uuid",
  "member_count": 0,
  "created_at": "2026-03-15T10:00:00Z",
  "updated_at": "2026-03-15T10:00:00Z"
}
```

**Errors:** `409` if a group with the same name already exists.

### List Groups

```
GET /api/groups?limit=25&offset=0
```

Lists all groups in the caller's organization with pagination.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `limit` | int | no | Results per page (1–100, default: 25) |
| `offset` | int | no | Pagination offset (default: 0) |

**Response:** `200`

```json
{
  "items": [
    {
      "id": "uuid",
      "name": "platform-team",
      "description": "Core platform engineering team",
      "org_id": "uuid",
      "member_count": 3,
      "created_at": "2026-03-15T10:00:00Z",
      "updated_at": "2026-03-15T10:00:00Z"
    }
  ],
  "total_count": 1,
  "offset": 0,
  "limit": 25,
  "has_more": false
}
```

### Get Group

```
GET /api/groups/{group_id}
```

Returns group details and its full member list.

**Response:** `200`

```json
{
  "group": {
    "id": "uuid",
    "name": "platform-team",
    "description": "Core platform engineering team",
    "org_id": "uuid",
    "member_count": 2,
    "created_at": "2026-03-15T10:00:00Z",
    "updated_at": "2026-03-15T10:00:00Z"
  },
  "members": [
    {
      "user_id": "uuid",
      "display_name": "Alice",
      "email": "alice@example.com",
      "role": "admin",
      "joined_at": "2026-03-15T10:00:00Z"
    }
  ]
}
```

### Update Group

```
PUT /api/groups/{group_id}
```

**Requires:** group admin or org admin+ role.

**Request Body:**

```json
{
  "name": "new-name",
  "description": "Updated description"
}
```

Both fields are optional, but at least one must be provided.

**Response:** `200` with the updated group object (same schema as Create Group response).

**Errors:** `409` if the new name conflicts with an existing group, `422` if no fields are provided.

### Delete Group

```
DELETE /api/groups/{group_id}
```

**Requires:** org admin+ role.

**Response:** `200`

```json
{"success": true}
```

### Add Group Member

```
POST /api/groups/{group_id}/members
```

**Requires:** group admin or org admin+ role. The target user must belong to the same organization.

**Request Body:**

```json
{
  "user_id": "uuid-of-user",
  "role": "member"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `user_id` | UUID | yes | User to add |
| `role` | string | no | `member` (default) or `admin` |

**Response:** `201`

```json
{
  "user_id": "uuid",
  "display_name": "Bob",
  "email": "bob@example.com",
  "role": "member",
  "joined_at": "2026-03-15T10:00:00Z"
}
```

**Errors:** `409` if the user is already a member.

### Remove Group Member

```
DELETE /api/groups/{group_id}/members/{user_id}
```

**Requires:** group admin or org admin+ role.

**Response:** `200`

```json
{"success": true}
```

### List Group Members

```
GET /api/groups/{group_id}/members
```

Returns all members of a group.

**Response:** `200`

```json
{
  "group_id": "uuid",
  "members": [
    {
      "user_id": "uuid",
      "display_name": "Alice",
      "email": "alice@example.com",
      "role": "admin",
      "joined_at": "2026-03-15T10:00:00Z"
    }
  ],
  "total_count": 1
}
```

---

## Multi-User Endpoints

These endpoints are always registered. Whether a call succeeds depends on the caller's role and
permissions, never on `LUCENT_MODE` — that variable is reporting only (it drives a label in the UI
and a log line). An instance with no organizations simply returns an empty list.

Each user currently belongs to exactly one organization. Sessions, API keys, roles, groups, and
resource access use that organization as the authenticated tenant context. A single identity cannot
join or switch between multiple organizations without a separate membership model.

### Users

Base path: `/api/users`

| Method | Path | Role | Description |
|--------|------|------|-------------|
| `GET` | `/me` | any | Get your own profile |
| `PATCH` | `/me` | any | Update your profile (email, display_name, avatar_url) |
| `GET` | `/` | member+ | List organization users (optionally filter by `?role=admin`) |
| `GET` | `/{user_id}` | member+ | Get a user by ID (same org only) |
| `POST` | `/` | admin+ | Create a user in your organization |
| `PATCH` | `/{user_id}` | admin+ | Update a user's profile or deactivate them |
| `PATCH` | `/{user_id}/role` | admin+ | Change a user's role (`member`, `admin`, `owner`; only a hyperadmin can assign `hyperadmin`) |
| `POST` | `/{user_id}/reset-password` | admin+ | Reset a user's password |
| `DELETE` | `/{user_id}` | admin+ | Delete a user and all their memories |

### Organizations

Base path: `/api/organizations`

Always registered. Access is enforced per endpoint by role (`hyperadmin`, `owner`, `admin`) and
permission; there is no mode-based mounting, so a missing permission yields `403`, never a `404`.

| Method | Path | Role | Description |
|--------|------|------|-------------|
| `GET` | `/current` | member+ | Get your organization |
| `PATCH` | `/current` | owner | Update organization name |
| `POST` | `/` | hyperadmin | Create an empty organization shell (no members) and seed its built-ins |
| `POST` | `/provision` | hyperadmin | **Create a complete tenant**: org + first admin + default API key + seeded built-ins (+ optional model) |
| `GET` | `/{organization_id}` | member+ | Get own organization; hyperadmins can get any organization (`?include_stats=true`) |
| `GET` | `/` | hyperadmin | List all organizations. Filters: `?search=`, `?status=active\|suspended`, `?include_stats=` |
| `PATCH` | `/{organization_id}` | hyperadmin | Update any organization's name |
| `DELETE` | `/{organization_id}` | hyperadmin | Permanently delete any organization. Requires `?confirm_name=<exact name>` |
| `POST` | `/{organization_id}/suspend` | hyperadmin | Suspend an organization without deleting its data |
| `POST` | `/{organization_id}/resume` | hyperadmin | Reactivate a suspended organization |
| `GET` | `/{organization_id}/users` | hyperadmin | List members (daemon identity hidden unless `?include_daemon=true`) |
| `POST` | `/{organization_id}/users` | hyperadmin | Add a member (`?mint_api_key=true` to also mint a key) |
| `PATCH` | `/{organization_id}/users/{user_id}/role` | hyperadmin | Change a member's role |
| `POST` | `/{organization_id}/users/{user_id}/reset-password` | hyperadmin | Temporary password, returned once |
| `POST` | `/{organization_id}/users/{user_id}/api-keys` | hyperadmin | Mint an API key for that member |
| `DELETE` | `/{organization_id}/users/{user_id}` | hyperadmin | Remove a member (refuses the last owner) |
| `GET` | `/{organization_id}/settings` | hyperadmin | Editable runtime settings for that tenant |
| `PUT` | `/{organization_id}/settings/{key}` | hyperadmin | Set (`{"value": ...}`) or reset (`{"reset": true}`) one setting |
| `GET` | `/instance/settings-schema` | hyperadmin | Key, type, default, bounds, and choices for every editable setting (describes a tenant that does not exist yet) |
| `GET` | `/instance/runtime` | hyperadmin | Configured LLM engine and the providers it can run |
| `GET` | `/instance/providers` | hyperadmin | Provider catalogue with the engines using each (`needs_api_key` flags the ones that take a key) |
| `GET` | `/instance/engines` | hyperadmin | Engines, accepted providers, and config fields |
| `GET` | `/{organization_id}/credentials` | hyperadmin | Which providers that tenant has a key for (values never returned) |
| `PUT` | `/{organization_id}/credentials/{provider}` | hyperadmin | Store a provider API key (`{"value": ...}`) under that tenant's scope |
| `DELETE` | `/{organization_id}/credentials/{provider}` | hyperadmin | Remove it so the instance credential applies again |
| `POST` | `/{organization_id}/providers/discover` | hyperadmin | Register the models the tenant's credentials expose |
| `GET` | `/{organization_id}/models` | hyperadmin | Models visible to the tenant, each flagged `owned` (org-scoped) |
| `POST` | `/{organization_id}/models` | hyperadmin | Define a model for that tenant and grant it |
| `POST` | `/{organization_id}/models/{model_id}/grant` | hyperadmin | Grant a model, copying it into the tenant if it is instance-shared |
| `PATCH` | `/{organization_id}/models/{model_id}` | hyperadmin | Enable/disable an **org-owned** model; shared rows return `409` |
| `GET` | `/{organization_id}/audit` | hyperadmin | That tenant's admin audit log |
| `GET` | `/instance/audit` | hyperadmin | Operator trail across all tenants. Filters: `?organization_id=`, `?action=` |
| `DELETE` | `/current` | owner | Delete organization (irreversible) |
| `POST` | `/current/transfer` | owner | Transfer ownership to another member |

Organization responses include `status` (`active` or `suspended`) and `suspended_at`.
With `include_stats=true` they also carry `user_count` (daemon identities excluded),
`admin_count`, `owner_names`, and `api_key_count`.

Suspended organizations cannot authenticate through sessions or API keys. Hyperadmins remain
authorized so they can inspect and reactivate a suspended organization.

Constraints the API enforces and reports as `4xx` rather than `500`:

- **One owner per organization** (`idx_one_owner_per_org`). Adding or promoting a second
  `owner` returns `409`; ownership must be *transferred* by the current owner. Removing the
  last owner returns `400`.
- **Unique names**, case-insensitive (migration 149). A duplicate returns `409`.
- **Tenant members never get `hyperadmin`.** Instance-wide access is granted only by
  `python -m lucent.hyperadmin`, never through a tenant route.

Instance-operator mutations are audit-logged twice: in the operator's own organization
(the durable trail, which survives tenant deletion) and in the affected tenant's log, so that
tenant's admins can see what changed. See `docs/instance-administration.md`.

Three concepts are deliberately separate, and conflating them is the usual cause of a tenant
whose chat does not work:

- **Provider credentials** are API keys stored per organization at the canonical
  `model_providers.<provider>.api_key` secret that the engines read.
- **Engine backends** (`/{organization_id}/backends`) are optional routing overrides
  (base URL, gateway, pinned model). A backend alone does not make a provider usable.
- **Models** must be enabled *and* granted. Usage is clearance-driven and a clearance can only
  point at an org-owned row, so a shared model is **copied** into the tenant by
  `POST /{organization_id}/models/{model_id}/grant` (id `<model>@<org-prefix>`) and then
  granted. Copying rather than moving matters: `models.id` is the primary key, so promoting the
  shared row would take the model away from every other tenant. `PATCH` refuses shared rows
  rather than silently changing every tenant.

### Audit Logs

Base path: `/api/audit`

| Method | Path | Role | Description |
|--------|------|------|-------------|
| `GET` | `/memory/{memory_id}` | any | Audit log for a memory (own actions, or org-wide for admins) |
| `GET` | `/user/{user_id}` | any/admin | Audit log for a user's actions |
| `GET` | `/organization` | admin+ | Full organization audit log |
| `GET` | `/recent` | admin+ | Recent audit entries for monitoring |

### Access Logs

Base path: `/api/access`

| Method | Path | Role | Description |
|--------|------|------|-------------|
| `GET` | `/memory/{memory_id}` | any | Access history for a memory |
| `GET` | `/user/{user_id}` | any/admin | A user's memory access activity |
| `GET` | `/most-accessed` | any | Most frequently accessed memories (`?organization_wide=true` for admins) |

### Sandboxes

Base path: `/api/sandboxes`

| Method | Path | Role | Description |
|--------|------|------|-------------|
| `POST` | `/` | any | Create a new sandbox instance |
| `GET` | `/` | any | List sandboxes (filtered by organization) |
| `GET` | `/{sandbox_id}` | any | Get sandbox details (org-scoped) |
| `POST` | `/{sandbox_id}/exec` | any | Execute a command in a sandbox |
| `GET` | `/{sandbox_id}/files` | any | List files in sandbox (default `/workspace`) |
| `GET` | `/{sandbox_id}/files/{path}` | any | Read a file from sandbox |
| `PUT` | `/{sandbox_id}/files/{path}` | any | Write a file to sandbox |
| `POST` | `/{sandbox_id}/stop` | any | Stop a running sandbox |
| `DELETE` | `/{sandbox_id}` | any | Permanently destroy a sandbox |

All instance endpoints verify the caller's organization matches the sandbox. Sandbox IDs from other organizations return `404`.

Sandbox availability is controlled per organization by the default-on Runtime Setting
`features.sandboxes_enabled` (`LUCENT_SANDBOXES_ENABLED` is the environment fallback).
When disabled, allocation endpoints return `409`; existing sandboxes remain listable and
deletable. Sandbox and task list/create responses include `sandboxes_enabled` and
`custom_tooling_enabled` so clients and planners can avoid requesting unavailable capacity.
Custom tooling uses the same setting because managed tools execute in Lucent sandboxes.

### Sandbox Templates

Base path: `/api/sandboxes/templates`

| Method | Path | Role | Description |
|--------|------|------|-------------|
| `POST` | `/` | any | Create a reusable sandbox template |
| `GET` | `/` | any | List templates for the organization |
| `GET` | `/{template_id}` | any | Get a template by ID |
| `PATCH` | `/{template_id}` | any | Update a template |
| `DELETE` | `/{template_id}` | any | Delete a template |
| `POST` | `/{template_id}/launch` | any | Launch a sandbox instance from a template |

Templates define reusable environment configurations (image, setup commands, resource limits, etc.) that can be referenced by tasks and schedules via `sandbox_template_id`.

Creating or launching templates returns `409` while `features.sandboxes_enabled` is off.
Template lists remain available and include the effective `sandboxes_enabled` and
`custom_tooling_enabled` values.

---

## Chat

Base path: `/api/chat`

The chat API provides streaming LLM responses with MCP tool access.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/stream-v2` | Stream a chat response via Server-Sent Events (agent-scoped events, page context) |
| `GET` | `/models` | List available chat models |
| `GET` | `/status` | Check chat availability and configured model |
| `GET` | `/sessions/{session_id}/usage` | Context-window usage for one conversation |

### Context usage

```
GET /api/chat/sessions/{session_id}/usage
```

Backs the composer's context bar. `context_tokens` is the conversation's
footprint — what the next turn will re-send — computed as the latest turn's
opening input (system prompt + replayed transcript + that turn's message) plus
that turn's final output. It is not a sum across turns and not the newest
provider call: a mid-turn tool round would overstate the latter, and the next
turn's first call would understate it, so the bar would appear to move backwards
without any compression taking place.

`context_window` is resolved from the model that actually served that turn, so
changing the model picker cannot rescale the same token count against the wrong
ceiling. Auto-model-selection arbiter calls are excluded: they are ledgered into
the session with `engine='decision'` and a few hundred prompt tokens, and are not
conversation context.

Returns `404` when the session has no conversational LLM calls yet.

### Chat replay context

Every chat turn is replayed to the model from two stores:

- `llm_messages` — the durable user and assistant prose rows.
- `llm_session_events` — each turn's tool calls, tool results, hook context and
  the assistant text produced around them.

`LLMSessionRepository.replay_messages()` reassembles both into the
`message_history` a model receives, with each turn's tool round inlined as an
already-executed step:

```
Tool call (already executed; result is final): list_remotes({"limit": 3})
Tool result (list_remotes): {"remotes": [...]}
```

Rationale: replaying prose alone showed a model its own narration ("let me
check…") with no results in between, which is the shape that produces fabricated
IDs and numbers. Tool payloads are per-turn cached by providers, so replaying
them costs little; omitting them costs correctness.

**Sizing is derived from the model's context window, not a row count.** A fixed
count is arbitrary in both directions: 200 short messages underfill a 1M-token
window, and 200 long ones overflow a 32k one. Replay walks back from the newest
message and keeps as much as fits 75% of the window, leaving room for the system
prompt, tool schemas, the current turn, and the answer. Models with no declared
window fall back to 32k. A misreported window is not silent: a provider that
rejects the request for exceeding its real limit surfaces as a clear error
naming the server's own numbers.

Two boundaries keep the replayed context honest:

- The window never *starts* on an assistant row. An orphaned assistant message at
  the old edge opens the model's context on its own words with no question
  attached — which a model reports as "the first message I see is from me".
- Budgeting drops the oldest rows, never the newest. Truncating the recent turn
  being answered is the one failure that makes context actively misleading.

Per-payload caps stay, so a single pathological payload cannot consume the whole
budget:

| Limit | Default | Purpose |
|-------|---------|---------|
| Tool output | 4,000 chars | Search results and file reads |
| Tool input | 1,000 chars | A tool input may be a whole file body |

Truncation is marked inline so the model knows the value was cut. Turns with no
captured events (history older than event capture) replay their persisted text
verbatim, so nothing is lost by enabling replay.

The transcript UI is unaffected: it continues to render from the raw event
history, so the person sees the complete record even where replay truncates.

### Tool permission and autonomy

```
POST /api/chat/stream-v2         { "tool_approval_mode": "auto" | "ask" | "autopilot" }
POST /api/chat/sessions          { "tool_approval_mode": ... }
PATCH /api/chat/sessions/{id}    { "tool_approval_mode": ... }
```

One setting, persisted on the session (`llm_sessions.metadata.tool_approval_mode`)
and applied to every later turn in the same conversation:

| Mode | Tools | Background completions |
|------|-------|------------------------|
| `auto` (default) | run without asking | reported, then wait for the person |
| `ask` | state-changing tools need approval; read-only run | reported, then wait |
| `autopilot` | run without asking | **start the next turn immediately** |

Autonomy is a property of the conversation rather than of the caller, so a
settled request can only continue a chat whose owner chose that. `autopilot`
never prompts for approval: a turn nobody is watching cannot block on a human,
which is also why it is not a separate switch from the tool mode — two controls
governing what the agent may do unprompted would eventually disagree.

### Background events in a conversation

A background completion (a request settling, a task finishing) is queued as input
on `llm_session_inbox` and drained by the same turn builder that serves a typed
message. There is no separate "reporting" turn: the continuation has the same
tool surface, approval policy and replay context as any other turn, so it can fix
what it just learned about instead of only describing it.

An event is stored as a `user`-role message — the role the model must read as
input — carrying `metadata.kind="system_event"`, so it replays but the transcript
does not present it as something the person said. Its input text opens with
`[background event]` and states plainly that it grants no new authority; the
turn's system prompt reinforces that and tells the model to act, or to ask with
`ask_user` when a decision is genuinely the person's.

In the transcript it collapses to one quiet line — "a message came back from this
conversation's background work", or the report's headline — that expands to the
full text and links to the request it came from (`/activity/{request_id}`, or
`#task-{task_id}` for a task-level outcome). An autonomous conversation can
produce many of these, and none of them is something the person wrote, so the row
is deliberately unobtrusive rather than a full message block.

The rendered line is built from a narrow `metadata.event` field — headline,
outcome kind, request/task ids, and the link — never from the row's full metadata.
That is a deliberate boundary: the same queue row carries `guidance` addressed to
the model ("diagnose it before you describe it"), and copying it into a transcript
row would show the person text about themselves.

Enqueue is idempotent. `pg_notify` is at-least-once and the catch-up sweep
re-derives the same outcomes from durable state, so each row carries the burst
identity its card uses, unique per session: a replay costs a no-op insert rather
than a duplicate turn.
