# Configuration

Lucent uses **Settings → Runtime Settings** as the canonical settings catalog. Runtime-safe values can be saved in the database by an admin or owner, while bootstrap and credential values are shown for visibility but remain locked/masked when they must be supplied before the database is available or through secret storage.

For DB-backed runtime settings, precedence is:

1. Database value saved for the workspace
2. Environment variable fallback
3. Built-in default

Resetting a runtime setting in the UI deletes the database value and returns it to environment/default fallback. Secrets are intentionally not stored in `runtime_settings`; use **Settings → Secrets**, **Settings → Connections**, or the configured secret provider for credentials. Copy `.env.example` to `.env` and customize bootstrap values as needed.

## Runtime Settings UI

Admins and owners can manage allowlisted settings in **Settings → Runtime Settings**. Editable saved values are stored in PostgreSQL, included in normal database backups, and loaded by the API/daemon at startup. The catalog includes model defaults, chat behavior, daemon timing, request/review gates, memory lifecycle/search rollout flags, server rate limits, and read-only visibility for bootstrap/credential settings.

Controls are generated from the setting catalog rather than treated as arbitrary strings. Boolean settings use explicit on/off switches, bounded numbers use numeric inputs, fixed choices use selectors, and URL settings use URL inputs. Model settings list the enabled models visible to the workspace, display their names and providers, and save the stable model ID. A configured model that is no longer available is shown as unavailable so it can be repaired or reset; it cannot be selected as a new value.

Validation is enforced in layers: the web route checks source-backed choices such as model IDs, the repository verifies each key and primitive type against the code-owned catalog, and PostgreSQL verifies that the JSON value shape matches its declared type. Environment variables remain supported as fallbacks and are coerced through the same primitive type definitions.

The UI shows the active source for each value:

- **Saved in DB** — workspace value takes precedence and is backed up with the database.
- **From env** — no database value exists, so the matching environment variable is used.
- **Default** — neither a database value nor environment variable is set.
- **Locked** — visible for audit/diagnostics, but managed outside the DB-backed runtime settings table.
- **Managed by your administrator** — the setting is controlled at the instance level (for example by a plan tier), so the workspace's admins and owner cannot change or reset it. Instance operators manage these through the hyperadmin API and the ops console; the operator's stated reason is shown in place of the editing controls.
- **Hidden** — secret material is masked and not persisted in `runtime_settings`.
- **Restart may be required** — the setting is loaded into process-level state; restart affected services after changing it.

## Server Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_URL` | *(required)* | PostgreSQL connection string |
| `LUCENT_HOST` | `0.0.0.0` | Server bind address |
| `LUCENT_PORT` | `8766` | Server port |
| `LUCENT_MODE` | `personal` | Reporting only (`personal` or `team`). Does **not** gate features; capability is decided by roles/permissions. A `team` label additionally reports whether `LUCENT_LICENSE_KEY` is valid |
| `LUCENT_LICENSE_KEY` | — | License key for team mode |
| `LUCENT_LOG_FORMAT` | `human` | Log output format (`human` or `json`) |
| `LUCENT_LOG_LEVEL` | `INFO` | Logging verbosity |
| `LUCENT_LOG_FILE` | *(none)* | Path to rotating log file (in addition to stdout) |
| `LUCENT_LOG_FILE_MAX_BYTES` | `10485760` | Max bytes per log file before rotation (10 MB) |
| `LUCENT_LOG_FILE_BACKUP_COUNT` | `5` | Number of rotated log files to keep |
| `LUCENT_LOG_MODULES` | *(none)* | Per-module log level overrides (comma-separated, e.g. `lucent.api=DEBUG,lucent.db=WARNING`) |
| `LUCENT_FILE_STORAGE_PATH` | `./data/files` | Root directory for the built-in local user-file provider. Compose and Helm mount durable storage at `/var/lib/lucent/files`. |
| `LUCENT_MAX_USER_FILE_BYTES` | `10485760` | Maximum size of one stored user file in bytes (10 MiB by default). |

User-file identity, ownership, provenance, and provider keys are stored in
PostgreSQL. File content uses the local provider by default. The provider
boundary is independent of request outputs and handoff references so external
backends such as Azure Blob Storage or Google Drive can be added without
changing user-facing file IDs or authorization rules.

## Authentication

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_AUTH_PROVIDER` | `basic` | Auth backend (`basic` or `api_key`) |
| `LUCENT_SESSION_TTL_HOURS` | `24` | Web session cookie lifetime in hours |
| `LUCENT_SECURE_COOKIES` | `true` | Cookie `Secure` flag. Set to `false` for local HTTP development without HTTPS |
| `LUCENT_SIGNING_SECRET` | *(secret storage)* | Optional override for the cookie/impersonation HMAC key. By default Lucent creates and reloads a system-managed secret via the configured secret provider (OpenBao Transit in local compose). |

## Networking & Security

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_RATE_LIMIT_PER_MINUTE` | `100` | Max requests per minute per API key |
| `LUCENT_LOGIN_RATE_LIMIT` | `5` | Max failed login attempts per IP before throttling |
| `LUCENT_TRUSTED_PROXIES` | *(none)* | Comma-separated trusted proxy IPs/CIDRs for `X-Forwarded-For` parsing (e.g. `172.17.0.0/16,10.0.0.1`) |
| `LUCENT_CORS_ORIGINS` | *(none)* | Allowed CORS origins (comma-separated). `*` allows all but logs a security warning |

## Secret Storage

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_SECRET_PROVIDER` | `auto` | Secret storage backend (`auto`, `builtin`, `transit`, `vault`, `aws`, or `azure`) |
| `LUCENT_SECRET_KEY` | *(required for builtin)* | Fernet encryption key for the builtin provider |
| `LUCENT_CREDENTIAL_KEY` | *(none)* | Fernet key for encrypting integration credentials (Slack/Discord tokens). Separate from `LUCENT_SECRET_KEY` |
| `VAULT_ADDR` | `http://openbao:8200` | OpenBao/Vault server address |
| `VAULT_TOKEN_FILE` | `/shared/vault-token` in Docker | Preferred local OpenBao token source; avoids putting the token in process env |
| `VAULT_TOKEN` | *(none)* | OpenBao/Vault authentication token override when a token file is not available |

For detailed secret storage configuration, see [Secret Storage](secret-storage.md).

## LLM Engine

Lucent engines come in two kinds:

- **`llm_access`** — `langchain`, the general LLM layer for plain
  text/reasoning models. Lucent owns the tool loop. It reaches any provider with
  an installed LangChain integration (OpenAI, Anthropic, Google, and — when the
  matching `langchain-*` package is installed — Groq, DeepSeek, Mistral,
  OpenRouter, xAI, and the rest), plus self-hosted OpenAI-compatible servers
  through the `custom` provider: llama.cpp's `llama-server`, vLLM, LM Studio, or
  a LiteLLM gateway.
- **`coding_agent`** — product-specific agent harnesses that bring their own
  agent loop, tools, and auth: `copilot` (GitHub Copilot SDK), `claude_code`
  (Claude Agent SDK), and `codex` (OpenAI Codex SDK).

Engine identity, capabilities, and config schemas live in one data-driven
registry (`lucent.llm.engine_registry`); every other surface derives from it.

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_LLM_ENGINE` | `langchain` | Configured default engine (`langchain`, `copilot`, `claude_code`, or `codex`). Used for a provider when it is compatible; Ollama always defaults to `langchain`. A model's own `engine` overrides it. |
| `LUCENT_ENGINE_AUTO_ROUTE` | `false` | When enabled, code/agentic work prefers a `coding_agent` engine and plain chat uses the general `llm_access` engine. Off keeps the configured default engine for every model. |
| `COPILOT_CLI_PATH` | auto-resolved | Path to the Copilot CLI; `bundled` opts into the SDK's own binary. When unset, the SDK resolves a CLI from `PATH` / the VS Code install and otherwise downloads a pinned runtime bundle into `~/.cache/github-copilot-sdk` on first use. The server warms that cache at startup so a user's first chat does not pay for it. |
| `LUCENT_CHAT_MODEL` | *(model registry default)* | Optional override for chat sessions |
| `LUCENT_MODEL_VALIDATION` | `strict` | Model validation mode: `strict` rejects unknown models, `lenient` allows them |
| `LUCENT_CHAT_MCP_URL` | `http://localhost:8766/mcp` | MCP URL for chat-initiated tool calls |
| `LUCENT_CHAT_TIMEOUT` | `300` | Chat session timeout in seconds |
| `LUCENT_API_KEY_PURGE_GRACE_DAYS` | `30` | How long past expiry an API key row is kept before the hourly reaper deletes it. Keys with no expiry are never eligible. |
| `LUCENT_API_KEY_PURGE_INTERVAL_SECONDS` | `3600` | How often the server reaps expired API keys. |
| `LUCENT_STALE_REAPER_INTERVAL_SECONDS` | `120` | How often the server runs the stale-task-claim reaper. |
| `LUCENT_SESSION_EXPERIENCE_SUMMARY_ENABLED` | `true` | Enable an extra skill-guided model call to write narrative experience memories for meaningful chat sessions |
| `LUCENT_SESSION_EXPERIENCE_MODEL` | *(model registry default)* | Optional model override for session experience summaries |
| `LUCENT_SESSION_EXPERIENCE_TIMEOUT` | `180` | Timeout in seconds for the session experience summary model call |
| `ANTHROPIC_API_KEY` | — | Anthropic API key for models running on the `langchain` engine |
| `OPENAI_API_KEY` | — | OpenAI API key for models running on the `langchain` engine |
| `GOOGLE_API_KEY` | — | Google API key for models running on the `langchain` engine |
| `OLLAMA_HOST` | `http://host.docker.internal:11434` | Ollama host URL for local models |
| `LUCENT_MODEL_BASE_URL` | — | Fallback base URL for a `langchain` engine backend when none is stored in the DB |
| `LUCENT_MODEL_API_KEY` | — | Fallback key for a `langchain` engine backend when none is stored in the secret provider |
| `GITHUB_TOKEN` | — | GitHub token for Copilot SDK authentication |

### Engine Backends

A **backend** binds one engine to one provider family with its own config and
credentials (**Settings → Models → Engine Backends**, or
`/api/admin/backends`). Models reference a backend via `models.backend_id`;
tasks pin one via `tasks.backend_id`, and a request's `backend_id` is inherited
by its tasks. Otherwise a model resolves through its own backend or pinned
`(engine, provider)` match, then its provider's default engine. A model/backend
pairing is valid only when the model's `provider` equals the backend's
`provider` (`validate_backend_selection` and `validate_engine_override` enforce
this). Workflows do not support a `backend_id` pin today. Backends are additive
— a model with no backend resolves exactly as before.

Non-secret config (base URL, wire protocol, local provider, gateway URL) is
stored on the backend; secret fields are stored in the secret provider and only
their key names appear on the backend. Each field has an environment-variable
fallback (for example the Copilot BYOK fields `COPILOT_PROVIDER_BASE_URL`,
`COPILOT_PROVIDER_TYPE`, `COPILOT_PROVIDER_API_KEY`, `COPILOT_MODEL`).

### Model Providers and Compatible Engines

Every model has a `provider` and a derived list of compatible `engines`. The
`engine` stored on the model is only its **default engine**, not a restriction.
The controlled map is:

| Provider | Compatible engines |
|---|---|
| `anthropic` | `langchain`, `copilot`, `claude_code` |
| `copilot` | `copilot` |
| `custom` | `langchain` (requires a backend that names the endpoint) |
| `google` | `langchain`, `copilot` |
| `lmstudio` | `copilot`, `codex` |
| `ollama` | `langchain`, `copilot`, `claude_code`, `codex` |
| `openai` | `langchain`, `copilot`, `codex` |
| `xai` | `copilot` |

Any other LangChain provider appears in the map once its integration package is
installed (for example `pip install langchain-groq` → `groq: [langchain]`). The
provider set is probed at runtime, not hardcoded, so a provider without its
package is omitted rather than offered and broken. The catalog lives in
`lucent.llm.langchain_providers`.

### Custom model endpoints (llama.cpp, vLLM, LM Studio, LiteLLM)

The `custom` provider is an OpenAI-compatible server you run. Create a
**Settings → Models → Custom endpoints** entry (or `POST /api/admin/backends`
with `engine=langchain, provider=custom`) carrying the endpoint URL; then use
**Sync Providers** to import the models it serves. Discovered models are created
disabled and bound to that endpoint via `models.backend_id`, so enabling one is
all that is needed to run it.

- The base URL accepts every shape people paste: `http://host:8080`,
  `http://host:8080/v1`, or a full `/v1/chat/completions` path. Discovery
  normalizes it to `<root>/v1/models`.
- An optional API key is stored in the secret provider (`secret_refs.api_key`
  on the backend). If none is set, Lucent sends the placeholder `not-required`,
  because OpenAI-compatible servers commonly demand a key they never check.
- A custom model bound to a backend always uses that backend's address and
  model name; the backend's `config.model` overrides the row's `api_model_id`.
- Endpoint URLs are admin-configured and are **not** SSRF-filtered: a llama.cpp
  server on `127.0.0.1` or a vLLM pod on a private subnet is the expected case.
  The URL is only ever contacted by the server/daemon using the organization's
  own stored credential.
- A `custom` model with no backend is refused at session start rather than being
  sent to a vendor API.

Default engine resolution is: an explicit default (`ollama` → `langchain`),
then the deployment's configured default engine (`LUCENT_LLM_ENGINE`) when
compatible, then `langchain`, then the first compatible engine. Naming a model
without a `backend_id` runs it on that default. To use another compatible
engine, pass that engine's `backend_id` — both the MCP `create_task` and the
request `backend_id` field accept it.

The same catalog is exposed as `provider_engine_map`, per-model `engines`, and
the flat `execution_targets` list by `list_available_models`; admin model lists
include `provider_label`, `default_engine`, and `compatible_engines`. **Settings
→ Models** shows an Engines column and a Default engine selector filtered to
compatible engines, with the map in the form help.

### Coding Engines

Three product harnesses run alongside the general `langchain` engine. Each is
backed by an official Python SDK that bundles (Claude Code) or auto-installs
(Codex) its own CLI, so no Node/npm or separate CLI install is required. These
ship in the base install — the engines are available out of the box:

| Engine | SDK | Notes |
|--------|-----|-------|
| `copilot` | `github-copilot-sdk` | GitHub Copilot harness |
| `claude_code` | `claude-agent-sdk` | Bundles the Claude Code CLI |
| `codex` | `openai-codex` | Pulls the Codex CLI runtime |

Each coding engine can run either **its own provider-native models** (Anthropic
for Claude Code, OpenAI/ChatGPT for Codex, GitHub-hosted for Copilot), other
hosted families the map above allows (Copilot authenticates Anthropic, OpenAI,
Google, and xAI models with the Copilot token), or models from a **local
provider**. Local providers are described non-specifically — a
provider declares which API surfaces it exposes, and each engine consumes the
surface it supports:

| Local provider | Surfaces | Claude Code | Copilot | Codex |
|---|---|---|---|---|
| `ollama` | `openai`, `anthropic`, `codex-oss` | ✅ `ANTHROPIC_BASE_URL` | ✅ BYOK | ✅ `model_provider` |
| `lmstudio` | `openai`, `codex-oss` | — | ✅ BYOK | ✅ `model_provider` |

Ollama >= 0.14 is required: that release serves the Anthropic Messages API that
Claude Code needs. To use a local provider with a coding engine, create an
**Engine Backend** with that `provider` (e.g. `engine=codex, provider=ollama`)
and pin it to a task via `tasks.backend_id` (or inherit a request's
`backend_id`). The base URL resolves `config.base_url` → env (`OLLAMA_HOST`) →
the provider default; Claude Code also accepts `ANTHROPIC_BASE_URL` and
`ANTHROPIC_AUTH_TOKEN`. Adding a new local provider is one spec in
`src/lucent/llm/local_providers.py` — no engine changes. Anthropic-native and
OpenAI-native models work the same way with a `provider=anthropic` /
`provider=openai` backend.

Ollama-discovered models use `langchain` as their default engine. Selecting such
a model by name alone therefore runs it on LangChain; pass a coding-engine
backend's `backend_id` to run that Ollama model on Claude Code, Codex, or
Copilot. A local provider (Ollama or LM Studio) needs a configured backend to
run on any coding engine — the model name alone never selects one.

### Model Reasoning Effort

Admins can configure selectable reasoning/thinking levels per model in
**Settings → Models**. Provider sync stores provider-reported levels as
`reasoning_efforts` on the model registry record. Lucent does not maintain a
global static enum of possible levels; if a provider catalog does not report
exact selectable values for a model, Lucent leaves the list blank and uses the
provider default.

Runtime mappings:

| Backend | Parameter sent |
|---------|----------------|
| GitHub Copilot SDK | `reasoning_effort` |
| Claude Code (`claude_code`) | `effort` |
| Codex (`codex`) | `model_reasoning_effort` |
| LangChain OpenAI | `reasoning_effort` |
| LangChain Anthropic | `effort` |
| LangChain Google GenAI | `thinking_level` |

Leave `reasoning_effort` unset to use the provider default. Choose higher
levels only for complex analysis where extra latency/cost is justified.

### Model Classification (decision models)

Every model carries an explicit classification, `model_class`, kept separate
from the task-flavored `category`:

| `model_class` | Meaning |
|---------------|---------|
| `language` | Standard chat LLM. Default for every model. |
| `decision` | System One decision model (Jev-style `choice`/`noul`/`score`, served locally by Ollama 0.35+ via `POST {OLLAMA_HOST}/v1/systemone`). |

Decision models never participate in chat-model selection, daemon task
dispatch, or the LangChain/Copilot chat engines — `select_model_for_task`
excludes them and chat validation rejects them with a clear message. Admins
set (or override) the classification in **Settings → Models**; provider sync
detects local decision models via a `decision`/`systemone` capability marker
or the known model families (`nimble`, `tev1`, `clef`) and classifies them
automatically.

Lucent exposes decision models through `lucent.llm.decision`:

```python
from lucent.llm import DecisionQuestion, DecisionRequest, decide

response = await decide(
    DecisionRequest(
        model_id="nimble",
        state={"ticket": "I was charged twice. Please refund the extra payment."},
        questions={
            "team": DecisionQuestion(
                name="team", type="choice",
                instructions="Which team should handle this ticket?",
                criteria={"billing": "Payments and refunds",
                          "technical": "Bugs and integrations",
                          "other": "None of the above"},
            ),
            "urgency": DecisionQuestion(
                name="urgency", type="score",
                instructions="How urgent is this ticket?",
                criteria=["Routine", "Soon", "Urgent"],
            ),
        },
    )
)
response.answers["team"].choice         # "billing"
response.answers["team"].probabilities  # {"billing": 0.985, ...}
```

`decide()` sends one HTTP request to `/v1/systemone` and answers every
question at once; answers are typed (`choice` → option plus per-option
probabilities, `noul` → true-probability, `score` → weighted rubric position
with its legend). Request limits mirror the server (1–64 questions, 2–255
choice options, 2–26 score levels, 64 KiB body) and are validated client-side
first. For local testing, start Ollama 0.35+, `ollama pull nimble`, and keep
`OLLAMA_HOST` pointed at it — provider discovery picks the decision model up
on the next sync.

## Token Limits

Administrators can cap how many tokens a model may consume, and choose who the
cap applies to. Configure it in **Settings → Token Limits** (`/settings/token-limits`).

### What a policy is

A policy names one or more models (or **All models**), a rolling window (1 hour
to 365 days), and up to three independent limits:

| Limit | Counts |
|---|---|
| Uncached input | Prompt tokens sent to the provider, excluding cache reads |
| Cached input | Prompt tokens served from the provider's prompt cache |
| Output | Tokens the model generates |

Each limit is optional, and a blank field means **unbounded** in that
dimension. A policy with no limit at all is rejected — it would silently
enforce nothing.

### Shared vs per-person pools

`scope_mode` decides how a budget is divided among the people the policy
covers:

- **Per person** (`individual`) — every covered person independently gets the
  full allowance.
- **Shared** (`global`) — one budget is drawn down by everyone the policy
  covers together.

### Assignments and combining policies

A policy is enforced only once it is assigned to a principal: the whole
organization, a group, or a single person. A policy may carry several
assignments, and **several policies can apply to one request**. Every
applicable policy is checked and the tightest remaining budget wins, which is
how "everyone gets 5M output tokens a day, but Engineering gets 50M" is
expressed as two policies.

Resolution order for a request: policies scoped to the requested model plus
policies scoped to **All models**, filtered to the ones assigned to the org,
to a group the user belongs to, or to the user directly. Disabled policies are
skipped.

### Choosing models

The model picker is a filterable checklist, so a policy can cover any set of
models in one row — "everything on Anthropic", or "the two models the support
agents use". A multi-model policy has **one** budget shared across the models it
lists, not one budget per model: usage on any of them draws the same pool down.
Use separate policies when the models should not share an allowance.

Selecting **All models** supersedes individual picks and covers every model,
including ones discovered later.

### Where enforcement happens

| Point | Behavior |
|---|---|
| Before the request | The prompt and system message are estimated. If the estimate cannot fit the remaining input budget, the request is refused with HTTP 403 and nothing is spent. An already-exhausted output budget refuses too. |
| During the request | Usage events are accumulated in memory and compared against the budget captured up front. Exceeding it cancels the session, so a runaway tool loop cannot spend a whole pool in one turn. |
| After the request | Real provider totals are re-checked against the ledger and any overshoot is logged. |

Enforcement is applied by wrapping every engine returned from the engine
registry, so all four engines (LangChain, Copilot, Claude Code, Codex) and any
engine added later inherit it. Decision models reach Ollama over raw HTTP and
are checked by `decide()` instead, when the call carries `audit_context`.

### Accounting

Consumption is read from `llm_token_usage`, the same ledger the Usage report
renders, so a limit can never disagree with reported usage. Windows are
rolling (measured back from now), so a burst across midnight cannot double an
allowance.

### Settings

| Key | Default | Meaning |
|---|---|---|
| `token_limits.enabled` | `true` | Master switch. Off keeps policies but checks nothing. |
| `token_limits.cache_ttl_seconds` | `15` | How long policy definitions are cached. Consumption is always read live. |

The daemon runs as its own process and re-reads policies after this TTL, so a
change made in the UI reaches it within that window.

### Failure behavior

A quota breach fails **closed** — the request is refused. An infrastructure
failure while reading policies (for example, a database hiccup) fails
**open** and the request proceeds with a warning, because a billing control
should not take the product down. Requests with no attributable principal
(system bootstrap and maintenance work) are not enforced.

### Schema

`token_quota_policies` holds the budget definitions (the model scope is a
`model_ids` array, with `'*'` meaning every model) and
`token_quota_assignments` binds them to principals (migration 152). Policy names
are unique per organization. Both tables start empty, so the feature costs
nothing until a policy is created.

### Proactive Memory Injection

The message hook can look up relevant accessible memories before the first
model call of a user turn. Its defaults favor a bounded search plan: it starts
with the latest meaningful sentence, then uses quoted/code/path/name anchors
and samples the middle and opening of a long message. The shared memory search
API is unchanged; these settings only control the hook's retrieval plan and
final injection filter.

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_INJECT_MIN_SIMILARITY` | `0.30` | Absolute minimum relevance score for injection. With the vector arm active this filters the **composite** score (0.70 lexical + 0.30 semantic), not a trigram similarity. |
| `LUCENT_INJECT_MAX_SCORE_DROP` | `0.15` | Maximum composite-score gap from a query window's best hit. Lower values favor precision; higher values favor recall. |
| `LUCENT_INJECT_MAX_TERMS` | `64` | Maximum meaningful terms retained from each selected message span. |
| `LUCENT_INJECT_MAX_QUERIES` | `5` | Maximum bounded searches for one message. Each extra search adds memory-server work. |
| `LUCENT_INJECT_FOLLOWUP_QUERY_TERMS` | `4` | Terms in each follow-up window after the initial eight-term lookup. |
| `LUCENT_INJECT_MAX_MEMORIES` | `3` | Maximum memories inserted into the model context per user message. |
| `LUCENT_INJECT_DECISION_GATE_ENABLED` | `false` | Env fallback for **Settings → Runtime Settings → Message injection decision gate**. Screens surviving injected memories with a decision-class model and keeps only those judged relevant to the conversation. |
| `LUCENT_INJECT_DECISION_GATE_MODEL` | *(first enabled decision model)* | Decision-class model for the injection screen. Leave blank to use the first enabled decision-class model (ordered by provider, name). |
| `LUCENT_INJECT_DECISION_GATE_THRESHOLD` | `0.7` | Minimum relevance probability for an injected memory to survive the decision-model screen. |

The two similarity thresholds were calibrated against the **lexical-only** score (the shipped help text cites content-matching queries around 0.52 and noise around 0.11). When `LUCENT_SEARCH_VECTOR_ENABLED` is on, the injection hook's scoped searches return the composite score instead, whose scale and spread differ: a strong paraphrase can rise, and a lexical-only match with weak semantic similarity can fall. The defaults (`0.30`, `0.15`) have **not** been re-measured against the composite and should be recalibrated against live scores before relying on them; treat them as a starting point, not a verified calibration. With the vector arm off they retain their original lexical meaning.

When the decision gate is enabled, the injection hook makes ONE extra
`/v1/systemone` call per user message after the similarity filters and
before the injection cap: the state carries the current message, the last
few turns of conversation, the chat project name, and one field per
surviving candidate memory (its ~1000-char search preview); the decision
model answers one `noul` relevance question per candidate, and only
memories scoring at or above the threshold are injected. The injection cap
still applies to the survivors. The memory chip in chat shows when the gate
ran (which model, how many candidates it gated out) and each injected
memory's relevance score, both live and on session replay.

The gate is fail-open — any gate error (model unavailable, endpoint
failure, timeout) leaves the pre-gate candidate set untouched, and a
rejected memory is never marked injected, so it may still be picked on a
later turn. This adds at most ~15s of bounded pre-model latency (warm
inference is tens of milliseconds; the budget covers one cold model load)
for a locally hosted decision model; the independent `LUCENT_DECISION_GATE_*`
settings above control the request pre-review gate, not this one.

## Memory Search

These control the hybrid lexical + semantic retrieval engine shared by `search_memories`, `search_memories_full`, and `/api/search`. The lexical side needs no configuration; the semantic side is the settings below.

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_SEARCH_VECTOR_ENABLED` | `true` | Master switch for the semantic (vector) arm. Off keeps the lexical engine and stops computing embeddings on write; existing vectors are left untouched. |
| `LUCENT_EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | fastembed model used for write-path and query embeddings. Stored on each row as `fastembed:<model>`, which is the compatibility key — vectors from different models are not comparable. Changing it requires re-embedding the corpus. Read-only in the UI because the weights are baked into the image. |
| `LUCENT_EMBEDDING_CACHE_DIR` | `/opt/models` | Directory holding the pre-downloaded model. The Dockerfile bakes the weights there and sets `LUCENT_EMBEDDING_CACHE_DIR=/opt/models` (and `FASTEMBED_CACHE_PATH=/opt/models`); the code default matches so the installed package resolves the same path without the env var. Read-only; requires a restart. |
| `LUCENT_EMBEDDING_BATCH_SIZE` | `32` | Maximum number of texts encoded in one model call for multi-text encodes (the backfill). It does not control the backfill's DB batch (that is `python -m lucent.memory.backfill --batch-size`, default 64). |
| `LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED` | `false` | Rollout flag for lifecycle filtering. When on, searches exclude `archived`/`forgotten` memories unless the caller passes `include_archived=true`. When off (shipped default), `include_archived` is accepted but has no effect. |

With the vector arm on, `similarity_score` is `0.70 × lexical + 0.30 × cosine similarity` for rows embedded with the current model. Rows that are un-embedded or carry a stale `embedding_model` keep their lexical score unchanged. The arm also admits a paraphrase-only hit when cosine similarity is at least 0.55. The arm runs only inside a clearance-scoped search, which is how the API and MCP callers issue it; an unscoped repository call stays lexical.

## Daemon Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_MAX_SESSIONS` | `3` | Max concurrent sub-agent sessions |
| `LUCENT_DAEMON_INTERVAL` | `15` | Minutes between cognitive cycles |
| `LUCENT_DAEMON_MODEL` | *(model registry default)* | Optional override for daemon sessions |
| `LUCENT_DAEMON_ROLES` | `all` | Enable specific loops: `cognitive`, `dispatcher`, `scheduler`, `autonomic` (comma-separated, or `all`) |
| `LUCENT_DAEMON_SOURCE_RELOAD` | `false` | Restart the daemon after watched source changes; enable only for local development, then restart the daemon |
| `LUCENT_MCP_URL` | `http://localhost:8766/mcp` | MCP server URL for memory access |
| `LUCENT_MCP_API_KEY` | — | API key for MCP authentication |
| `LUCENT_STALE_HEARTBEAT_MINUTES` | `30` | Minutes before a daemon heartbeat is considered stale |
| `DAEMON_DATABASE_URL` | — | Restricted DB connection for daemon API key provisioning (uses `lucent_daemon` role) |

### Daemon Timing

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_DISPATCH_POLL_SECONDS` | `60` | How often the dispatcher checks for pending tasks |
| `LUCENT_SCHEDULER_CHECK_SECONDS` | `60` | How often the scheduler checks for due schedules |
| `LUCENT_AUTONOMIC_INTERVAL` | `8` | Cognitive cycles between autonomic maintenance runs |
| `LUCENT_AUTONOMIC_MINUTES` | *(calculated)* | Time-based autonomic interval (overrides cycle-based if set) |
| `LUCENT_LEARNING_INTERVAL` | *(2× autonomic)* | Cognitive cycles between learning extraction runs |
| `LUCENT_LEARNING_MINUTES` | *(calculated)* | Time-based learning interval (overrides cycle-based if set) |

### Daemon Sessions

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_SESSION_TIMEOUT` | `3600` | Overall session timeout in seconds (1 hour) |
| `LUCENT_SESSION_IDLE_TIMEOUT` | `300` | Idle session timeout in seconds (5 minutes) |
| `LUCENT_LANGCHAIN_MAX_TOOL_ROUNDS` | `100` | Maximum consecutive LangChain tool-call rounds per session. The default bound interrupts and requeues the task on exhaustion rather than marking it complete; `0` disables the bound (a looping model is then limited only by the session timeout). |
| `LUCENT_WATCHDOG_TIMEOUT` | `900` | Watchdog timeout for stuck sessions (15 minutes) |
| `LUCENT_MAX_RESULT_LENGTH` | `8000` | Maximum characters stored from sub-agent results |

### Daemon Review & Approval

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_AUTO_APPROVE` | `false` | Env fallback for **Settings → Runtime Settings → Auto-approve daemon-created requests**. When `false`, daemon/cognitive requests require human approval via the review queue before work begins. User/API/scheduled requests are always auto-approved. |
| `LUCENT_SKIP_POST_REVIEW` | `false` | Env fallback for **Settings → Runtime Settings → Skip automatic post-completion review**. When `true`, bypasses the daemon's automatic post-completion quality review. By default, finished work goes through an internal review task that auto-approves or sends back for rework. |
| `LUCENT_REQUIRE_APPROVAL` | `false` | When `true`, completed requests transition to `review` status for human sign-off instead of going directly to `completed`. |
| `LUCENT_REQUEST_REVIEW_MODEL` | *(daemon default)* | Model for request-level post-completion review |
| `LUCENT_REQUEST_REVIEW_AGENT_TYPE` | `request-review` | Agent type for post-completion review |
| `LUCENT_REQUEST_REVIEW_FALLBACK_AGENT_TYPE` | `code` | Fallback agent type if review agent not found |
| `LUCENT_DECISION_GATE_ENABLED` | `false` | Env fallback for **Settings → Runtime Settings → Decision-model pre-review gate**. Runs a cheap decision-model screening of the completed work before spawning the LLM review task. |
| `LUCENT_DECISION_GATE_MODEL` | *(first enabled decision model)* | Decision-class model for the pre-screen. Leave blank to use the first enabled decision-class model (ordered by provider, name). |
| `LUCENT_DECISION_GATE_THRESHOLD` | `0.7` | Minimum probability per pre-screen question to count as passing. |
| `LUCENT_DECISION_GATE_STATE_CHAR_BUDGET` | `16000` | Character budget for the state sent to the decision endpoint (roughly 4 chars/token; the state is re-sent per question). |
| `LUCENT_DECISION_GATE_TASK_RESULT_CHAR_BUDGET` | `2000` | Per-task result excerpt budget inside the pre-screen state. |

#### Decision-model pre-review gate

When **Settings → Runtime Settings → Decision-model pre-review gate** is enabled, the request review lifecycle asks a decision model (Ollama 0.35+ System One: `model_class="decision"`, e.g. `nimble`) one cheap `noul` question per concern in a single `/v1/systemone` call:

- `request_fulfilled` / `not_blocked` — did the completed outputs accomplish the request, free of unresolved blockers?
- `contracts_satisfied` — when any task carries an `output_contract`: does every structured payload satisfy the contract *in intent and meaning*, not merely schema-valid it? One additional question per contracted task verifies each payload individually.
- `deliverables_durable` — when a `target_repo` or recorded outputs exist: are the deliverables durably captured?

If every asked question scores at or above the threshold, the request is **auto-completed without an LLM review session**. If any question scores below it, the ordinary (deeper, LLM-based) review task is created with a `DECISION PRE-SCREEN FINDINGS` block listing the failed items — the reviewer verifies them and directs rework explicitly.

The gate is fail-open: disabled flag, no available decision model, or an endpoint error falls back to the standard review. Requests with failed/`needs_review` tasks, linked memories requiring review-agent updates, or a `target_repo` never auto-approve — the pre-screen findings still surface, but the full review runs.

#### Decision steps as tasks

Decision-class models can also run as ordinary dispatchable tasks (`agent_type="decision-step"`) instead of a chat session, both created directly on a request and as workflow actions. Availability is not feature-flagged: a step is addable when at least one decision-class model is accessible to the requesting principal, and the daemon re-checks access at dispatch.

The step is configured by a `decision_config` JSON document (validated at every creation surface — REST `POST /api/requests/{id}/tasks`, MCP `create_task`, workflow actions, and the workflow wizard):

```json
{
  "questions": [
    {"name": "report_complete", "type": "noul", "instructions": "Did the prior step finish the audit?"}
  ],
  "state": {"extra_hint": "focus on the security section"},
  "model": "nimble",
  "threshold_policy": {"questions": {"report_complete": {"min": 0.6}}, "on_fail": "fail_task"}
}
```

- `questions` — 1–64 ordered questions; `noul` (probability), `score` (2–26 legend levels), or `choice` (2–255 options, classification — never thresholded). Names ≤128 chars, unique.
- `state` — optional literal string fields merged last, over the generated state.
- `threshold_policy` — optional per-question minimums (`{"min": 0.6}` or a bare float) plus `on_fail`: `"fail_task"` (default) fails the task on a miss and blocks downstream stages, or `"needs_review"` routes the step to review. Without a policy, answers are always recorded as output regardless of score.
- `output_contract` and `decision_config` are mutually exclusive (schema-shaped output vs. decision answers).

In the workflow wizard and the workflow edit page, every step card carries a visible two-way kind toggle — **Agent task** vs. **Decision check** — that reshapes the card: Decision check reveals a structured Decision editor (per-question rows: name, type with an explanation of what the type means, instructions, per-type options, optional minimum), a failure-action select for when a minimum is missed, and a collapsed Advanced section holding extra state fields and the raw `decision_config` JSON (which still overrides the fields above when non-empty), while the instructions, agent select, sandbox, and structured-output controls hide and the step's model list swaps to decision-class models — or "Daemon decision default (resolves at dispatch)". Agent task keeps the ordinary agent form and full chat-model list; the underlying form fields are unchanged either way (the toggle only drives the step's agent type), saving a decision step with the wrong kind still fails with a step-named validation message, and toggling back does not discard typed questions.

At dispatch the daemon claims the task, builds state from the request, the task itself, and completed sibling tasks' results (a decision step can score an upstream step's output against it), then answers all questions in a single `/v1/systemone` call. The answers land as the task's human-readable result plus a structured payload (`result_structured`: answers, scores, choices, per-question thresholds) that downstream task context and the reviewer can read. Decision-model token usage is recorded under `engine="decision"`. A decision step never inherits a chat model default.

#### Approval Flow

Requests go through a two-stage gate:

1. **Pre-work approval** (`LUCENT_AUTO_APPROVE`): Controls whether daemon-initiated requests need human approval before any tasks are dispatched. When disabled (`false`), these requests appear in the Review Queue with an "Approve — Start Work" button. Rejected requests are cancelled and generate a learning memory.

2. **Post-completion review** (`LUCENT_REQUIRE_APPROVAL`): Controls whether finished requests need human sign-off. When enabled (`true`), requests that complete successfully go to `review` status and appear in the Review Queue's "Completed Work Review" section.

### Daemon Fusion Dispatch

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_FUSION_BEST_OF_N_ENABLED` | `false` | Env fallback for **Settings → Runtime Settings → Fusion best-of-N**. Lets tasks configured with fusion mode `best_of_n` run against several candidate chat models scored by a decision-model arbiter. |
| `LUCENT_FUSION_SYNTHESIS_ENABLED` | `false` | Env fallback for **Settings → Runtime Settings → Fusion synthesis**. Lets tasks configured with fusion mode `synthesize` merge the candidate responses into one answer in an extra chat session. |
| `LUCENT_FUSION_REFINE_LOOP_ENABLED` | `false` | Env fallback for **Settings → Runtime Settings → Fusion refine loop**. Allows best-of-N dispatches one bounded refine pass (re-run with critique, re-score; kept only if strictly better). |
| `LUCENT_FUSION_MAX_CANDIDATES` | `4` | Maximum candidate models allowed in a `fusion_config` (per-config values clamp to this, 2–8). |
| `LUCENT_FUSION_ARBITER_MODEL` | *(blank / first enabled decision model)* | Decision-class model used as the arbiter when the task's `fusion_config` does not name one. Leave blank to use the first enabled decision-class model (ordered by provider, name). |
| `LUCENT_FUSION_ARBITER_TIMEOUT_SECONDS` | `60` | Timeout for each arbiter `/v1/systemone` call. One retry is attempted on error before scoring degrades. |

#### Fusion dispatch (best-of-N, synthesis, refine)

Fusion runs **inside a single task's dispatch cycle**: instead of one chat session, the daemon fans out N candidate chat sessions (named `…-cand-1`, `…-cand-2`, …), asks a decision-class model (Ollama 0.35+ System One, e.g. `nimble`) to score every candidate against the task's authored questions, and ships the winner through the ordinary completion path. It is entirely opt-in per task — a task carries a `fusion_config` JSON document (authored via REST `POST /api/requests/{id}/tasks`, MCP `create_task`, or workflow actions, each rejecting configs while the mode's flag is off) and the daemon checks the flag again at dispatch:

- **Flag off**: the task dispatches as a normal single-model task with a `fusion_disabled` event — flipping a flag mid-flight never strands a queued task.
- **Unsupported shape** (sandboxed task, `decision-step` agent, agent-required tools present): `fusion_unsupported` event → normal single-model path.
- **Enabled + supported**: each candidate runs sequentially in its own session; `fusion_candidate_done` fires per candidate and a final `fusion_completed` event carries the full comparison metadata.

The `fusion_config` shape (validated at every authoring surface; `arbiter.questions` uses the same question schema as decision steps — see [*Decision steps as tasks*](#decision-steps-as-tasks)):

```json
{
  "mode": "best_of_n",
  "candidates": {"models": ["m1", "m2"]} | {"count": 3},
  "arbiter": {
    "model": "nimble",
    "questions": [{"name": "fulfilled", "type": "noul", "instructions": "Is the request fulfilled?"}],
    "threshold_policy": {"questions": {"fulfilled": {"min": 0.7}}, "on_fail": "needs_review"}
  },
  "refine": {"model": "m1", "max_refine_passes": 1}
}
```

- `mode` — `best_of_n` (pick the top-scoring candidate) or `synthesize` (merge the candidates in one extra chat session, then re-score the merged answer); `candidates.models` (2+ unique chat-class models) and `candidates.count` (filled from the task's model first, then accessible models round-robin) are mutually exclusive.
- `arbiter` — required questions (1–64, `noul`/`score`/`choice`), optional explicit `model` (falls back to `LUCENT_FUSION_ARBITER_MODEL`, then the first enabled decision model), optional `threshold_policy` on the winner's aggregate.
- `refine` — best-of-N only: the best candidate text plus the failing arbiter questions feed a bounded critique-and-rescore loop (1–2 passes); the refined result ships only when it scores **strictly** better, and a refine failure never fails the task (`fusion.refine_loop_enabled` gates it).
- `synthesis` (with `mode: "synthesize"`) — names the chat model that merges the candidates, each excerpted to 3k characters, steered by the per-candidate score table.

Scoring: the arbiter is asked the authored questions **once per candidate** (prefixed `cand0_fulfilled`, `cand1_fulfilled`, …) in one `/v1/systemone` call per batch, so aggregates are directly comparable; ties and threshold failures break deterministically (highest normalized aggregate, then fewer failing thresholds, then earlier candidate). Candidates run sequentially inside one dispatch, so an enabled fusion task spends several full chat sessions' worth of tokens up front — the `fusion_completed` event's `totals` object (candidate/arbiter/synthesis/refine input- and output-token sums) plus `engine="decision"` arbiter ledger rows exist so admins can compare against a single-model baseline before keeping the flags on. Fusion tasks cannot use sandboxes, required tools, or `decision_config`; their `output_contract` still applies to the shipped result. Full candidate texts are not persisted — only the winner's result plus per-candidate excerpts in the event metadata.

### Auto Model Selection

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_MODEL_AUTO_SELECTION_ENABLED` | `false` | Env fallback for **Settings → Runtime Settings → Auto model selection**. Enables the `model="auto"` sentinel and, while on, routes model-unset daemon tasks (and model-unset chat messages) through the selection arbiter. |
| `LUCENT_MODEL_AUTO_SELECTION_MODEL` | *(blank / first enabled decision model)* | Decision-class model used as the selection arbiter. Leave blank to use the first enabled decision-class model via the ordinary decision-model resolution. |
| `LUCENT_MODEL_AUTO_SELECTION_CONFIDENCE` | `0.6` (`0.05`–`0.99`) | Confidence floor for adopting the arbiter's pick; lower results fall back to the caller's default chain. |
| `LUCENT_MODEL_AUTO_TIMEOUT_SECONDS` | `60` | Timeout for each arbiter `/v1/systemone` call. One retry is attempted on error before resolution degrades. |

#### How auto selection works

Every surface keeps its pre-auto default chain; auto selection **only** runs while the flag is on, and any resolution failure behaves exactly like the flag being off (fail-open):

- **Triggers** — daemon tasks: the reserved sentinel `model="auto"` (authorable via REST, MCP, the web edit form, workflow actions, and schedule overrides; refused with `422 Auto model selection is disabled` while the flag is off) or, while the flag is on, **no model set at all**. Chat: `model="auto"` from the picker (or an unset model while the flag is on). Decision-step tasks never take the sentinel.
- **Rule filters run first** — candidates must be enabled (and decision-class models are never chat candidates); an image-bearing chat message requires `supports_vision`; and when a model declares a context window (`> 0`), it must fit the estimated prompt size plus 8k headroom. Models with an unknown window (0) are never filtered on suspicion. Candidates are capped at 32 options, keeping the default chain's pick in the pool.
- **One `choice` question** — a decision-class model answers `best_model` over the surviving model ids, given task title/description/agent type (or the chat message excerpt) and each model's metadata line (name, category, tags, context window, notes). Models tagged with a parameter count (`763b`, `31b`, …) surface it in both the metadata line and the choice criteria (`… (fast, 763B params)`), and the instructions ask for size-matching — simple, short requests go to small models, not heavyweights.
- **Answer rule** — unknown option or probability below the confidence floor falls back; a tie (top-two within 0.10 probability) goes to the default chain's pick when it is the runner-up; a single surviving model is chosen directly without consulting the arbiter.
- **Observability** — daemon dispatch emits `model_auto_selected` (chosen source, probabilities, survivors, dropped reasons, arbiter usage) or `model_auto_disabled` (sentinel encountered with the flag off); the arbiter's own token spend lands in the token-usage ledger with `engine="decision"`, and chat sessions stash an `auto_selection` summary in session metadata; in chat the streaming `session` event also carries a live `model_selected` payload, and the rendered turn shows a quiet note (picked model + confidence, or the fallback reason when the arbiter degraded), persisted on the assistant message so it survives replays.
- **One-shot on tasks** — dispatch persists the resolved concrete model back onto the task (`tasks.model`), so retries never re-consult the arbiter. Chat consults per message but persists the resolved model on the session row.

Background daemon passes (memory maintenance, rejection processing, decomposition backfill) deliberately skip auto selection — internal hygiene stays on the cheap default chain.

### Daemon Git Operations


| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_ALLOW_GIT_COMMIT` | `false` | Allow the daemon to create git commits |
| `LUCENT_ALLOW_GIT_PUSH` | `false` | Allow the daemon to push to remote (requires `LUCENT_ALLOW_GIT_COMMIT=true`) |

## Connections & Feature Flags

Controls the **Settings → Connections** page and per-feature gating of personal access tokens, env-token claim, OAuth, workspace integrations, and the GitHub App. Defaults are tuned for friendly local/open-source use.

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_CONNECTIONS_PAT_ENABLED` | `true` | Show the PAT entry form and accept `POST /settings/connections/pat`. When `false`, UI hides the form and the backend rejects with `403 feature_disabled`. |
| `LUCENT_CONNECTIONS_ENV_TOKEN_CLAIM_ENABLED` | `true` | Show the env-token detection card and accept `POST /settings/connections/env/claim`. Also gates the `GITHUB_TOKEN` fallback used in repo-existence checks (never user ACL). |
| `LUCENT_CONNECTIONS_OAUTH_ENABLED` | `true` | Show OAuth "Connect with …" buttons. Per-provider visibility additionally requires `LUCENT_OAUTH_<PROVIDER>_CLIENT_ID` to be set. |
| `LUCENT_WORKSPACE_INTEGRATIONS_ENABLED` | `true` | Show the **Workspace connections** section and load workspace rows. When `false`, the section is hidden and the read model short-circuits. |
| `LUCENT_GITHUB_APP_ENABLED` | `false` | Enable GitHub App install rows and `app_installation_can_see_repo()` queries. Does **not** affect user ACL. |
| `LUCENT_REQUIRE_USER_GITHUB_CONNECTION_FOR_REPO_ACL` | `false` | Strict mode: deny repo access for users without a personal GitHub credential. When `false`, no-credential users are allowed for back-compat. |

Per-provider OAuth client configuration (read by `LUCENT_CONNECTIONS_OAUTH_ENABLED`):

| Variable | Description |
|----------|-------------|
| `LUCENT_OAUTH_GITHUB_CLIENT_ID` / `_CLIENT_SECRET` | GitHub OAuth app credentials |
| `LUCENT_OAUTH_SLACK_CLIENT_ID` / `_CLIENT_SECRET` | Slack OAuth app credentials |
| `LUCENT_OAUTH_JIRA_CLIENT_ID` / `_CLIENT_SECRET` | Jira OAuth app credentials |

For the full two-tier model, recommended setup profiles (simple / team / enterprise), and the GitHub repo ACL rule, see [Connections](connections.md).

## Sandbox Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `LUCENT_SANDBOX_BACKEND` | `docker` | Sandbox backend: `docker`, `kubernetes`, or `aci`. Unknown values fail closed |
| `LUCENT_SANDBOX_BRIDGE_API_URL` | `http://host.docker.internal:8766/api` | API URL accessible from inside sandboxes. On ACI this must be the Lucent server URL; the Docker default is rejected |
| `LUCENT_SANDBOX_BRIDGE_IMAGE` | `lucent-sandbox:base` | Python-capable image for the trusted MCP bridge sidecar |
| `DOCKER_HOST` | *(system default)* | Docker daemon socket URL for sandbox creation |
| `LUCENT_SANDBOX_K8S_NAMESPACE` | `lucent-sandboxes` | Namespace for Kubernetes sandbox pods and NetworkPolicies |
| `LUCENT_SANDBOX_KUBECONFIG` | *(in-cluster or default config)* | Optional kubeconfig path used outside a cluster |
| `AZURE_SUBSCRIPTION_ID` | *(required for ACI)* | Subscription used by the ACI management client (`DefaultAzureCredential`) |
| `LUCENT_SANDBOX_ACI_RESOURCE_GROUP` | *(required for ACI)* | Resource group for ACI container groups |
| `LUCENT_SANDBOX_ACI_SUBNET_ID` | *(required for ACI)* | Delegated VNet subnet id; groups get a Private IP and no public endpoint |
| `LUCENT_SANDBOX_ACI_IDENTITY_ID` | *(optional)* | **Dedicated** user-assigned identity for private ACR (`*.azurecr.io`) pulls. Attached to **both** the group `identity` and `imageRegistryCredentials[].identity` because ACI requires both; public images get no identity. Must hold only `AcrPull` on the registry and no other role anywhere — see the warning below |
| `LUCENT_SANDBOX_ACI_LOCATION` | *(required for ACI)* | Azure region for container groups |
| `LUCENT_SANDBOX_ACI_ALLOW_SUBNET_EGRESS` | `0` | Acknowledge that ACI cannot enforce a per-sandbox allowlist; `1` permits `allowlist` sandboxes to rely on subnet-wide NSG egress |

> **ACI pull identity is reachable from sandbox code.** ACI mandates that the
> same user-assigned identity appear in both the container group's `identity`
> block and `imageRegistryCredentials[].identity`; without the group identity,
> a private ACR pull fails with `InvalidImageRegistryIdentity`. This is a
> platform constraint, not a Lucent design choice. The backend attaches the
> identity **only** when the image comes from `*.azurecr.io`, and never sends
> a registry username, password, or key. Untrusted code in any container of
> the group can reach IMDS and obtain a token for that identity. The
> mitigation is scope, not secrecy: `LUCENT_SANDBOX_ACI_IDENTITY_ID` must name
> a **dedicated** pull identity whose only role assignment is `AcrPull` on the
> container registry. It must never be the app, controller, or provisioner
> identity. A token then grants registry read (pull images) and nothing else:
> no storage, database, Key Vault, application API, or tenant data. Terraform
> provisions the identity with exactly `AcrPull`; the backend cannot verify
> the role, so the live PoC checks that no other role assignments exist. See
> `docs/sandbox-azure-poc.md`.

Templates share image, repository, setup, environment, working directory,
resource, network, and lifecycle settings across all backends. Docker bind
mounts are local-runtime settings and only appear in the UI when the Docker
backend is active. ACI ignores bind mounts (no host bind mounts), cannot build
Dockerfiles, and applies the template working directory to exec sessions rather
than a container-level `workingDir`. ACI supports only
`securityContext.privileged` (it rejects `runAsUser`, capabilities, and seccomp),
so the sandbox image must ship a non-root `USER`;
`sandbox-images/Dockerfile.base` does. A private ACI group still requires a
non-empty `ipAddress.ports`, so the backend declares one unused high port; it is
not a public endpoint (the group is Private with no DNS name label).

Resource enforcement is platform-dependent. Docker applies `memory_limit` and
`cpu_limit`, and `disk_limit` only when the storage driver supports quotas (a
warning is logged otherwise). Kubernetes applies memory/CPU to the user
container and `disk_limit` as the workspace `emptyDir.sizeLimit`. **ACI cannot
enforce `disk_limit`** — an `emptyDir` has no size quota — so the value is
accepted but best-effort; ACI also clamps CPU/memory to the container-group
maximum.

Network modes mean different things per backend, so do not treat `none` as
uniform egress isolation:

- **Docker** — `none` gives the container no network at all; `bridge` is full
  egress on the sandbox bridge network; `allowlist` installs in-container
  iptables rules restricted to `allowed_hosts` (requires `NET_ADMIN` and
  iptables in the image, and fails closed if it cannot be applied).
- **Kubernetes** — `none` applies a default-deny egress NetworkPolicy;
  `bridge` applies no egress policy (full egress); `allowlist` applies a
  NetworkPolicy allowing `allowed_hosts`, DNS, and the Lucent API host. The
  isolated modes require a CNI plugin that enforces NetworkPolicy.
- **ACI** — there is no per-container-group network policy and the group is
  always private with no public IP. `none` and `bridge` both leave actual
  egress to the delegated subnet's NSG (they do not differ in enforcement);
  `allowlist` cannot be enforced per sandbox and fails closed unless
  `LUCENT_SANDBOX_ACI_ALLOW_SUBNET_EGRESS=1` acknowledges the subnet-wide
  deviation.

## Docker Compose

### Database

| Variable | Default | Description |
|----------|---------|-------------|
| `POSTGRES_PASSWORD` | `change-me-insecure-dev-password` | PostgreSQL password for local Docker Compose only |
| `LUCENT_DB_PORT` | `5433` | Host port for the PostgreSQL container |
| `DAEMON_DB_PASSWORD` | `change-me-insecure-daemon-password` | Password for the restricted `lucent_daemon` database role in local Docker Compose |

### Observability Stack

Enable with `docker compose --profile observability up -d`:

| Variable | Default | Description |
|----------|---------|-------------|
| `OTEL_ENABLED` | `false` | Enable OpenTelemetry instrumentation |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4317` | OTLP collector endpoint |
| `OTEL_SERVICE_NAME` | `lucent` | Service name for traces |
| `OTEL_GRPC_PORT` | `4317` | Host port for OTLP gRPC |
| `OTEL_HTTP_PORT` | `4318` | Host port for OTLP HTTP |
| `PROMETHEUS_PORT` | `9090` | Host port for Prometheus UI |
| `JAEGER_UI_PORT` | `16686` | Host port for Jaeger UI |
| `GRAFANA_PORT` | `3001` | Host port for Grafana |
| `GRAFANA_ADMIN_USER` | `admin` | Grafana admin username |
| `GRAFANA_ADMIN_PASSWORD` | `lucent` | Grafana admin password |

For observability setup details, see [Observability](observability.md).

### Daemon workers

Plain `docker compose up` starts `daemon-1`, which is the always-on controller: it spawns
and supervises the ephemeral per-org worker containers that dispatch work. Extra capacity
comes from the warm floor, not from additional daemon services:

```bash
# Keep N workers ready per organization even with an empty queue (0 = scale to zero).
LUCENT_DAEMON_WORKER_MIN_WARM=1 docker compose up -d daemon-1
```

Uses the same daemon environment variables listed above. See `docker-compose.yml` for the
`daemon-1` service definition.

## Docker Deployment

### Full Stack

Run PostgreSQL, OpenBao, the Lucent server, and one daemon worker:

```bash
docker compose up -d
docker compose logs -f lucent
```

### Database Only

For local development, run just the database:

```bash
docker compose up -d postgres
```

### Persistent Storage

Data is stored in Docker volumes (`lucent_data`, `openbao_shared`). To backup:

```bash
docker compose exec postgres pg_dump -U lucent lucent > backup.sql
```

## Related Documentation

- [Getting Started](getting-started.md) — installation and first-run setup
- [Deployment Guide](deployment-guide.md) — production deployment
- [Connections](connections.md) — two-tier connections model and feature-flag profiles
- [Secret Storage](secret-storage.md) — secret storage providers in detail
- [Observability](observability.md) — metrics, traces, dashboards
- [Security Model](security-model.md) — authentication and access control
