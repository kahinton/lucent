"""Global Lucent runtime settings and feature flags.

Safe, non-secret settings are allowlisted here and can be persisted in the
database per organization. Existing environment variables remain the fallback
source when no database value exists, which keeps container/deployment defaults
working while allowing admins to manage day-to-day settings from the UI.

This module deliberately exposes synchronous accessors because settings are
read inside hot database/query paths. Database values are loaded into an
in-process cache at startup and refreshed after settings UI changes.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

from lucent.llm.engine_registry import engine_names as _engine_names
from lucent.logging import get_logger

logger = get_logger(__name__)

# Engines selectable as the deployment default, derived from the engine registry
# (single source of truth) rather than a hardcoded tuple.
_LLM_ENGINE_CHOICES: tuple[str, ...] = tuple(_engine_names(implemented_only=True))

# fastembed model baked into the image. The canonical identifier stored in
# ``memories.embedding_model`` (``fastembed:<name>``) is defined once in
# ``lucent.memory.embeddings``, which imports this default so the literal is
# never duplicated.
DEFAULT_EMBEDDING_MODEL_NAME = "BAAI/bge-small-en-v1.5"

RuntimeSettingType = Literal["boolean", "integer", "float", "string", "json"]
RuntimeSettingSource = Literal["database", "environment", "default"]
RuntimeSettingControl = Literal["auto", "toggle", "select", "model", "url", "text"]
RuntimeSettingOptionSource = Literal["models", "decision_models"]


@dataclass(frozen=True)
class RuntimeSettingDefinition:
    """Metadata and validation rules for an admin-editable setting."""

    key: str
    env_var: str
    value_type: RuntimeSettingType
    default: Any
    title: str
    section: str
    description: str
    help_text: str = ""
    min_value: int | float | None = None
    max_value: int | float | None = None
    editable: bool = True
    choices: tuple[str, ...] = ()
    sensitive: bool = False
    requires_restart: bool = False
    read_only_reason: str = ""
    control: RuntimeSettingControl = "auto"
    option_source: RuntimeSettingOptionSource | None = None
    allow_empty: bool = False


_RUNTIME_SETTING_DEFINITIONS: tuple[RuntimeSettingDefinition, ...] = (
    RuntimeSettingDefinition(
        key="features.sandboxes_enabled",
        env_var="LUCENT_SANDBOXES_ENABLED",
        value_type="boolean",
        default=True,
        title="Sandboxes and custom tooling",
        section="Features",
        description="Allow sandbox-backed tasks and custom managed tools in this organization.",
        help_text=(
            "Disabling sandboxes also disables custom managed-tool execution. "
            "Existing definitions and queued tasks are preserved but cannot run."
        ),
    ),
    RuntimeSettingDefinition(
        key="features.remote_engine_session_enabled",
        env_var="LUCENT_REMOTE_ENGINE_SESSION",
        value_type="boolean",
        default=False,
        title="Remote engine sessions",
        section="Features",
        description=(
            "Allow a task pinned to a registered remote to run a full "
            "model-driven agent session on that machine."
        ),
        help_text=(
            "A remote is a host Lucent does not control. Enabling this lets a "
            "task sent to one run a real agent — the model chooses commands and "
            "file edits with no human present to approve them — instead of "
            "running commands the task already carried. A per-task, "
            "MCP-only scoped key is minted for each session and the controller "
            "still decides the agent, model, and tool surface. Leave off unless "
            "you trust the registered remotes."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.shadow_forget_enabled",
        env_var="LUCENT_SHADOW_FORGET_ENABLED",
        value_type="boolean",
        default=False,
        title="Shadow forgetting sidecar",
        section="Memory lifecycle",
        description="Record lifecycle scoring sidecar data while memory operations run.",
        help_text=(
            "Useful for rollout and diagnostics. Leave off unless you are "
            "evaluating memory lifecycle behavior."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.search_exclude_archived_enabled",
        env_var="LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED",
        value_type="boolean",
        default=False,
        title="Exclude archived memories from search",
        section="Memory search",
        description="Hide archived and forgotten memories from normal search results by default.",
        help_text="Callers can still explicitly include archived results when supported.",
    ),
    RuntimeSettingDefinition(
        key="memory.search_vector_enabled",
        env_var="LUCENT_SEARCH_VECTOR_ENABLED",
        value_type="boolean",
        default=True,
        title="Vector embeddings for memory search",
        section="Memory search",
        description=(
            "Embed memory content on write so semantic (vector) search can rank "
            "memories by meaning instead of words alone."
        ),
        help_text=(
            "Embedding never blocks a memory write: if the encoder is "
            "unavailable the memory is still saved with a NULL embedding and a "
            "warning is logged. Disable to stop computing embeddings without "
            "removing the model from the image."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.embedding_model",
        env_var="LUCENT_EMBEDDING_MODEL",
        value_type="string",
        default=DEFAULT_EMBEDDING_MODEL_NAME,
        title="Embedding model",
        section="Memory search",
        description="fastembed model used to produce memory embeddings.",
        help_text=(
            "The stored embedding_model identifier is the compatibility key for "
            "lookups: vectors produced by different models are not comparable. "
            "Changing this requires re-embedding existing memories, so it is "
            "configured in the environment and baked into the image."
        ),
        editable=False,
        requires_restart=True,
        read_only_reason=(
            "The model weights are baked into the image at build time, and "
            "changing the model invalidates existing embeddings."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.embedding_cache_dir",
        env_var="LUCENT_EMBEDDING_CACHE_DIR",
        value_type="string",
        default="/opt/models",
        title="Embedding model cache directory",
        section="Memory search",
        description="Directory containing the pre-downloaded fastembed model files.",
        help_text=(
            "The image bakes the model into this path so encoding works with "
            "the network disabled. Only change it for a development checkout "
            "that downloads the model itself."
        ),
        editable=False,
        requires_restart=True,
        read_only_reason="The model cache is populated into the image at build time.",
    ),
    RuntimeSettingDefinition(
        key="memory.embedding_batch_size",
        env_var="LUCENT_EMBEDDING_BATCH_SIZE",
        value_type="integer",
        default=32,
        title="Embedding batch size",
        section="Memory search",
        description="Maximum number of texts encoded in one model call during backfill.",
        min_value=1,
        max_value=256,
    ),
    RuntimeSettingDefinition(
        key="memory.search_vitality_boost_enabled",
        env_var="LUCENT_SEARCH_VITALITY_BOOST_ENABLED",
        value_type="boolean",
        default=False,
        title="Vitality-boosted search ranking",
        section="Memory search",
        description="Blend memory vitality into search ranking instead of using similarity alone.",
        help_text=(
            "This is a rollout flag. Enable after verifying vitality scores are "
            "healthy for the workspace."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.search_vitality_boost_alpha",
        env_var="LUCENT_SEARCH_VITALITY_BOOST_ALPHA",
        value_type="float",
        default=0.15,
        title="Vitality boost weight",
        section="Memory search",
        description=(
            "Controls how strongly vitality nudges search ranking when vitality "
            "boost is enabled."
        ),
        min_value=0.0,
    ),
    RuntimeSettingDefinition(
        key="memory.search_vitality_boost_log_sample_rate",
        env_var="LUCENT_SEARCH_VITALITY_BOOST_LOG_SAMPLE_RATE",
        value_type="float",
        default=0.0,
        title="Search comparison log sample rate",
        section="Observability",
        description="Fraction of searches that log old-vs-new ranking comparisons.",
        help_text=(
            "Use temporarily during rollout. 0 disables comparison logs; 1 logs "
            "every eligible search."
        ),
        min_value=0.0,
        max_value=1.0,
    ),
    RuntimeSettingDefinition(
        key="memory.search_vitality_boost_log_top_n",
        env_var="LUCENT_SEARCH_VITALITY_BOOST_LOG_TOP_N",
        value_type="integer",
        default=10,
        title="Search comparison top-N",
        section="Observability",
        description="Number of ranked results to compare in search rollout logs.",
        min_value=1,
        max_value=50,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_min_similarity",
        env_var="LUCENT_INJECT_MIN_SIMILARITY",
        value_type="float",
        default=0.30,
        title="Message injection similarity threshold",
        section="Memory lifecycle",
        description=(
            "Minimum similarity_score for a memory to be proactively injected "
            "on a user message (injection-layer filter)."
        ),
        help_text=(
            "Calibrated against live search scores: content-matching queries "
            "score ~0.52+, filler/noise queries ~0.11. Lower it only if useful "
            "memories stop arriving."
        ),
        min_value=0.0,
        max_value=1.0,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_max_score_drop",
        env_var="LUCENT_INJECT_MAX_SCORE_DROP",
        value_type="float",
        default=0.15,
        title="Message injection relevance spread",
        section="Memory lifecycle",
        description=(
            "Maximum similarity-score drop from a query window's best result "
            "for a memory to be injected."
        ),
        help_text=(
            "Use a smaller value for higher precision or a larger value for "
            "higher recall. The absolute similarity threshold still applies."
        ),
        min_value=0.0,
        max_value=1.0,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_max_terms",
        env_var="LUCENT_INJECT_MAX_TERMS",
        value_type="integer",
        default=64,
        title="Message injection term cap",
        section="Memory lifecycle",
        description=(
            "Maximum terms extracted from a user message for the proactive "
            "memory search. The hook draws bounded queries from the full "
            "message rather than reducing it to its opening terms."
        ),
        min_value=1,
        max_value=64,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_max_queries",
        env_var="LUCENT_INJECT_MAX_QUERIES",
        value_type="integer",
        default=5,
        title="Message injection search cap",
        section="Memory lifecycle",
        description="Maximum bounded memory searches run for one user message.",
        help_text=(
            "The hook gives priority to the latest request, then samples other "
            "parts of a long message and its anchors. Raise carefully: "
            "each additional search adds memory-server work."
        ),
        min_value=1,
        max_value=8,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_followup_query_terms",
        env_var="LUCENT_INJECT_FOLLOWUP_QUERY_TERMS",
        value_type="integer",
        default=4,
        title="Message injection follow-up window",
        section="Memory lifecycle",
        description="Terms per follow-up search window for a long user message.",
        help_text=(
            "Smaller windows make retrieval less dependent on matching every "
            "detail in a long request."
        ),
        min_value=2,
        max_value=8,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_max_memories",
        env_var="LUCENT_INJECT_MAX_MEMORIES",
        value_type="integer",
        default=3,
        title="Message injection memory cap",
        section="Memory lifecycle",
        description=(
            "Maximum memories injected per user message by the proactive "
            "injection pipeline."
        ),
        min_value=1,
        max_value=10,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_decision_gate_enabled",
        env_var="LUCENT_INJECT_DECISION_GATE_ENABLED",
        value_type="boolean",
        default=False,
        title="Message injection decision gate",
        section="Memory lifecycle",
        description=(
            "Screen surviving injected memories with a decision-class model "
            "and keep only those judged relevant to the current conversation."
        ),
        help_text=(
            "Runs after the similarity filters and before the injection cap, "
            "so the decision model decides among candidates that already "
            "passed scoring. Requires an Ollama 0.35+ host with a "
            "decision-class model. Fail-open: gate errors leave injection "
            "unchanged."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.inject_decision_gate_model",
        env_var="LUCENT_INJECT_DECISION_GATE_MODEL",
        value_type="string",
        default="",
        title="Message injection decision model",
        section="Memory lifecycle",
        description=(
            "Decision-class model used to screen injected memories for "
            "conversation relevance."
        ),
        control="model",
        option_source="decision_models",
        allow_empty=True,
        help_text=(
            "Leave blank to use the first enabled decision-class model "
            "(models ordered by provider, name)."
        ),
    ),
    RuntimeSettingDefinition(
        key="memory.inject_decision_gate_threshold",
        env_var="LUCENT_INJECT_DECISION_GATE_THRESHOLD",
        value_type="float",
        default=0.7,
        title="Message injection decision threshold",
        section="Memory lifecycle",
        description=(
            "Minimum relevance probability for an injected memory to "
            "survive the decision-model gate."
        ),
        min_value=0.0,
        max_value=1.0,
    ),
    RuntimeSettingDefinition(
        key="memory.inject_decision_gate_timeout_seconds",
        env_var="LUCENT_INJECT_DECISION_GATE_TIMEOUT",
        value_type="integer",
        default=25,
        title="Message injection decision timeout",
        section="Memory lifecycle",
        description=(
            "How long the decision-model gate may take before the turn "
            "proceeds uninjected."
        ),
        help_text=(
            "The gate runs inline, before the model answers, so this is a "
            "latency budget rather than a hard failure: on timeout the "
            "pre-gate candidates are injected unfiltered. A decision model "
            "held in memory answers in tens of milliseconds, but loading it "
            "costs roughly 6-11s on the reference machine, and it is evicted "
            "whenever a larger local model runs. The default leaves headroom "
            "for that reload; raise it on slower hardware, lower it when "
            "responsiveness matters more than filtering precision."
        ),
        min_value=1,
        max_value=120,
    ),
    RuntimeSettingDefinition(
        key="projects.context_enabled",
        env_var="LUCENT_PROJECT_CONTEXT_ENABLED",
        value_type="boolean",
        default=True,
        title="Project context injection",
        section="Projects",
        description="Inject project instructions and files into chats that belong to the project.",
        help_text="Turn off to disable project context injection without moving chats.",
    ),
    RuntimeSettingDefinition(
        key="files.max_bytes_per_file",
        env_var="LUCENT_MAX_USER_FILE_BYTES",
        value_type="integer",
        default=10 * 1024 * 1024,
        title="Max bytes per file",
        section="Files",
        description=(
            "Largest single upload or revision, in bytes, that one user file may store."
        ),
        help_text=(
            "Checked before any bytes reach the storage provider, so an oversized "
            "upload fails fast. The legacy LUCENT_MAX_USER_FILE_BYTES env var is "
            "still honoured as the fallback."
        ),
        min_value=1,
    ),
    RuntimeSettingDefinition(
        key="files.max_bytes_per_user",
        env_var="LUCENT_MAX_USER_FILE_BYTES_PER_USER",
        value_type="integer",
        default=1024 * 1024 * 1024,
        title="Max bytes per user",
        section="Files",
        description=(
            "Total bytes one user may store across all files and revisions."
        ),
        help_text=(
            "Counts every revision of the user's live files, not just the current "
            "content, because revisions are retained. Bytes from a deleted file "
            "keep counting until the storage provider's soft-delete window "
            "(files.soft_delete_retention_days) has passed, because the provider "
            "still stores them. Defaults to 1 GiB."
        ),
        min_value=1,
    ),
    RuntimeSettingDefinition(
        key="files.max_bytes_per_org",
        env_var="LUCENT_MAX_USER_FILE_BYTES_PER_ORG",
        value_type="integer",
        default=10 * 1024 * 1024 * 1024,
        title="Max bytes per organization",
        section="Files",
        description=(
            "Total bytes the whole organization may store across all users' files "
            "and revisions."
        ),
        help_text=(
            "A ceiling above the per-user cap so one tenant cannot exhaust disk. "
            "As with the per-user cap, deleted file bytes count until the "
            "provider's soft-delete window expires. Defaults to 10 GiB."
        ),
        min_value=1,
    ),
    RuntimeSettingDefinition(
        key="files.soft_delete_retention_days",
        env_var="LUCENT_FILE_SOFT_DELETE_RETENTION_DAYS",
        value_type="integer",
        default=7,
        title="Storage soft-delete retention",
        section="Files",
        description=(
            "Days the storage provider keeps deleted blobs recoverable. Bytes "
            "from deleted files stay counted against the file quotas for this "
            "window."
        ),
        help_text=(
            "Must agree with the provider's actual soft-delete retention. The "
            "Azure deployment sets it with the storage_soft_delete_retention_days "
            "Terraform variable (default 7 days) and the two have to match: a "
            "value below the provider's window under-counts stored bytes and "
            "lets deleted data be replaced; a higher value is conservative. Set "
            "0 only when every provider deletes immediately."
        ),
        min_value=0,
        max_value=365,
    ),
    RuntimeSettingDefinition(
        key="requests.daemon_auto_approve",
        env_var="LUCENT_AUTO_APPROVE",
        value_type="boolean",
        default=False,
        title="Auto-approve daemon-created requests",
        section="Requests",
        description="Let daemon/cognitive requests start without waiting for human approval.",
        help_text=(
            "User, API, and scheduled requests are already auto-approved. This "
            "only affects daemon-originated work."
        ),
    ),
    RuntimeSettingDefinition(
        key="definitions.require_admin_approval_for_managed_tools",
        env_var="LUCENT_REQUIRE_ADMIN_TOOL_APPROVAL",
        value_type="boolean",
        default=False,
        title="Require admin approval for managed tools",
        section="Definitions",
        description="Require an administrator to approve a tool after its owner approves it.",
    ),
    RuntimeSettingDefinition(
        key="definitions.require_admin_approval_for_hooks",
        env_var="LUCENT_REQUIRE_ADMIN_HOOK_APPROVAL",
        value_type="boolean",
        default=False,
        title="Require admin approval for hooks",
        section="Definitions",
        description="Require an administrator to approve a hook after its owner approves it.",
    ),
    RuntimeSettingDefinition(
        key="requests.skip_post_completion_review",
        env_var="LUCENT_SKIP_POST_REVIEW",
        value_type="boolean",
        default=False,
        title="Skip automatic post-completion review",
        section="Requests",
        description=(
            "Send completed requests straight to completed instead of an "
            "internal review step."
        ),
        help_text=(
            "Keep this off for safer autonomous work; enable only when review "
            "throughput is more important than quality gates."
        ),
    ),
    RuntimeSettingDefinition(
        key="requests.require_completion_approval",
        env_var="LUCENT_REQUIRE_APPROVAL",
        value_type="boolean",
        default=False,
        title="Require human approval for completed requests",
        section="Requests",
        description="Move completed requests to human review before final completion.",
        help_text="Separate from automatic post-completion review; this is a human sign-off gate.",
    ),
    RuntimeSettingDefinition(
        key="requests.review_model",
        env_var="LUCENT_REQUEST_REVIEW_MODEL",
        value_type="string",
        default="",
        title="Request review model",
        section="Requests",
        description="Model override for request-level post-completion review.",
        help_text="Leave blank to use the daemon/default model selector.",
        control="model",
        option_source="models",
        allow_empty=True,
    ),
    RuntimeSettingDefinition(
        key="requests.review_agent_type",
        env_var="LUCENT_REQUEST_REVIEW_AGENT_TYPE",
        value_type="string",
        default="request-review",
        title="Request review agent type",
        section="Requests",
        description="Preferred agent type for request-level post-completion review tasks.",
    ),
    RuntimeSettingDefinition(
        key="requests.review_fallback_agent_type",
        env_var="LUCENT_REQUEST_REVIEW_FALLBACK_AGENT_TYPE",
        value_type="string",
        default="code",
        title="Request review fallback agent type",
        section="Requests",
        description="Fallback agent type when the dedicated review agent is unavailable.",
    ),
    RuntimeSettingDefinition(
        key="requests.decision_gate_enabled",
        env_var="LUCENT_DECISION_GATE_ENABLED",
        value_type="boolean",
        default=False,
        title="Decision-model pre-review gate",
        section="Requests",
        description=(
            "Run a cheap decision-model screening of completed work before "
            "spawning the LLM review task."
        ),
        help_text=(
            "When the pre-screen passes, the request is auto-completed without "
            "an LLM review session. When it fails, findings are attached to "
            "the review task. Requests with failed tasks, linked memories to "
            "update, or a target repo always go through the full review. "
            "Requires an Ollama 0.35+ host with a decision-class model "
            "available."
        ),
    ),
    RuntimeSettingDefinition(
        key="requests.decision_gate_model",
        env_var="LUCENT_DECISION_GATE_MODEL",
        value_type="string",
        default="",
        title="Decision pre-review model",
        section="Requests",
        description="Decision-class model used for the pre-review screening.",
        control="model",
        option_source="decision_models",
        allow_empty=True,
        help_text=(
            "Leave blank to use the first enabled decision-class model "
            "(models ordered by provider, name)."
        ),
    ),
    RuntimeSettingDefinition(
        key="requests.decision_gate_threshold",
        env_var="LUCENT_DECISION_GATE_THRESHOLD",
        value_type="float",
        default=0.7,
        title="Decision pre-review pass threshold",
        section="Requests",
        description="Minimum probability per pre-screen question to count as passing.",
        min_value=0.0,
        max_value=1.0,
    ),
    RuntimeSettingDefinition(
        key="fusion.best_of_n_enabled",
        env_var="LUCENT_FUSION_BEST_OF_N_ENABLED",
        value_type="boolean",
        default=False,
        title="Fusion best-of-N",
        section="Fusion",
        description=(
            "Let tasks configured with fusion mode 'best_of_n' run against "
            "several candidate chat models, with a decision-model arbiter "
            "scoring the candidates and the best aggregate winning."
        ),
        help_text=(
            "Off by default. While off, new best-of-n fusion configs are "
            "rejected at authoring time and any queued fusion task "
            "dispatches as a normal single-model task. Candidates run "
            "sequentially inside one dispatch, so enabled tasks use several "
            "times the tokens of a single-model run — measure via the "
            "fusion_completed task event before keeping it on."
        ),
    ),
    RuntimeSettingDefinition(
        key="fusion.synthesis_enabled",
        env_var="LUCENT_FUSION_SYNTHESIS_ENABLED",
        value_type="boolean",
        default=False,
        title="Fusion synthesis",
        section="Fusion",
        description=(
            "Let tasks configured with fusion mode 'synthesize' merge N "
            "candidate chat responses into one answer, steered by the "
            "decision-model scores of each candidate."
        ),
        help_text=(
            "Off by default. Synthesis adds an extra chat session on top of "
            "the candidate fan-out, so it spends more tokens up front than "
            "best-of-N — compare fusion_completed event totals against a "
            "flags-off baseline before enabling widely."
        ),
    ),
    RuntimeSettingDefinition(
        key="fusion.refine_loop_enabled",
        env_var="LUCENT_FUSION_REFINE_LOOP_ENABLED",
        value_type="boolean",
        default=False,
        title="Fusion refine loop",
        section="Fusion",
        description=(
            "Allow best-of-n fusion dispatches one bounded refine pass: "
            "re-run with the best candidate plus the failing arbiter "
            "questions as structured critique, then re-score."
        ),
        help_text=(
            "Off by default. The refined result is kept only when it scores "
            "strictly better than the winner; passes are bounded by the "
            "config's max_refine_passes (1-2)."
        ),
    ),
    RuntimeSettingDefinition(
        key="fusion.max_candidates",
        env_var="LUCENT_FUSION_MAX_CANDIDATES",
        value_type="integer",
        default=4,
        title="Fusion candidate cap",
        section="Fusion",
        description=(
            "Maximum number of chat-model candidates allowed in a "
            "fusion_config (per-config values are clamped to this)."
        ),
        min_value=2,
        max_value=8,
        help_text=(
            "Every additional candidate is another full chat session per "
            "fusion dispatch; keep this low until you have measured fusion "
            "token spend against a single-model baseline."
        ),
    ),
    RuntimeSettingDefinition(
        key="fusion.arbiter_model",
        env_var="LUCENT_FUSION_ARBITER_MODEL",
        value_type="string",
        default="",
        title="Fusion arbiter model",
        section="Fusion",
        description=(
            "Decision-class model used to score fusion candidates when the "
            "task's fusion_config does not name one."
        ),
        control="model",
        option_source="decision_models",
        allow_empty=True,
        help_text=(
            "Leave blank to use the first enabled decision-class model "
            "(models ordered by provider, name)."
        ),
    ),
    RuntimeSettingDefinition(
        key="models.auto_selection_enabled",
        env_var="LUCENT_MODEL_AUTO_SELECTION_ENABLED",
        value_type="boolean",
        default=False,
        title="Auto model selection",
        section="Auto model selection",
        description=(
            "Let an arbiter pick the best model for tasks that do not name one "
            "(or set model to 'auto'): rule filters narrow the accessible "
            "chat models, then a decision-model choice question picks the "
            "most fitting survivor."
        ),
        help_text=(
            "Off by default. While off, authored model='auto' values are "
            "rejected at authoring time and model-less resolution keeps the "
            "existing default chain (daemon model, then category heuristics). "
            "A decision-class arbiter model adds a System One call per "
            "auto-resolved task or chat message."
        ),
    ),
    RuntimeSettingDefinition(
        key="models.auto_selection_model",
        env_var="LUCENT_MODEL_AUTO_SELECTION_MODEL",
        value_type="string",
        default="",
        title="Auto-selection arbiter model",
        section="Auto model selection",
        description=(
            "Decision-class model used by auto model selection to pick the "
            "best model for a task."
        ),
        control="model",
        option_source="decision_models",
        allow_empty=True,
        help_text=(
            "Leave blank to use the first enabled decision-class model "
            "(models ordered by provider, name)."
        ),
    ),
    RuntimeSettingDefinition(
        key="models.auto_selection_confidence",
        env_var="LUCENT_MODEL_AUTO_SELECTION_CONFIDENCE",
        value_type="float",
        default=0.6,
        title="Auto-selection confidence floor",
        section="Auto model selection",
        description=(
            "Minimum arbiter confidence in its top model pick; below the "
            "floor the choice falls back to the standard default chain."
        ),
        min_value=0.05,
        max_value=0.99,
        help_text=(
            "Raise it to make auto selection more conservative (falls back "
            "more often); lower it to let marginal picks through."
        ),
    ),
    RuntimeSettingDefinition(
        key="models.default_model",
        env_var="LUCENT_DEFAULT_MODEL",
        value_type="string",
        default="",
        title="Default model",
        section="Models & LLM",
        description=(
            "Workspace-wide preferred default model when it is enabled in the "
            "model registry."
        ),
        help_text="Leave blank to let Lucent choose the first enabled general-purpose model.",
        control="model",
        option_source="models",
        allow_empty=True,
    ),
    RuntimeSettingDefinition(
        key="models.chat_model",
        env_var="LUCENT_CHAT_MODEL",
        value_type="string",
        default="",
        title="Chat model",
        section="Models & LLM",
        description="Preferred default model for chat sessions.",
        help_text="Leave blank to use the workspace default model.",
        control="model",
        option_source="models",
        allow_empty=True,
    ),
    RuntimeSettingDefinition(
        key="models.daemon_model",
        env_var="LUCENT_DAEMON_MODEL",
        value_type="string",
        default="",
        title="Daemon model",
        section="Models & LLM",
        description="Preferred default model for daemon sessions and autonomous work.",
        help_text=(
            "Leave blank to let each task select an authorized model. "
            "Changes apply to active daemon workers automatically."
        ),
        control="model",
        option_source="models",
        allow_empty=True,
    ),
    RuntimeSettingDefinition(
        key="models.llm_engine",
        env_var="LUCENT_LLM_ENGINE",
        value_type="string",
        default="langchain",
        title="LLM engine",
        section="Models & LLM",
        description=(
            "Default engine for model execution when a model does not override it."
        ),
        choices=_LLM_ENGINE_CHOICES,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="models.engine_auto_route",
        env_var="LUCENT_ENGINE_AUTO_ROUTE",
        value_type="boolean",
        default=False,
        title="Auto-route by task type",
        section="Models & LLM",
        description=(
            "When enabled, code/agentic work prefers a coding-agent engine and "
            "plain chat uses the general LLM engine. Off keeps the configured "
            "default engine for every model unless a model or task overrides it."
        ),
    ),
    RuntimeSettingDefinition(
        key="models.validation_mode",
        env_var="LUCENT_MODEL_VALIDATION",
        value_type="string",
        default="strict",
        title="Model validation mode",
        section="Models & LLM",
        description="Whether unknown model IDs are rejected or allowed.",
        choices=("strict", "lenient"),
    ),
    RuntimeSettingDefinition(
        key="token_limits.enabled",
        env_var="LUCENT_TOKEN_LIMITS_ENABLED",
        value_type="boolean",
        default=True,
        title="Enforce token limits",
        section="Token limits",
        description=(
            "Check configured token limits before each model request and stop "
            "sessions that exceed them."
        ),
        help_text=(
            "This is the master switch for the whole feature. Turning it off "
            "keeps every policy and its assignments intact but lets requests run "
            "unchecked — useful to get out of trouble during rollout. With no "
            "policies configured this has no effect."
        ),
    ),
    RuntimeSettingDefinition(
        key="token_limits.cache_ttl_seconds",
        env_var="LUCENT_TOKEN_LIMITS_CACHE_TTL_SECONDS",
        value_type="integer",
        default=15,
        title="Policy cache lifetime (seconds)",
        section="Token limits",
        description=(
            "How long policy definitions are cached before being re-read. "
            "Consumption is always read live."
        ),
        help_text=(
            "Lower values make new or edited policies take effect sooner, at the "
            "cost of one extra query per request. The daemon runs in a separate "
            "process, so this also bounds how quickly its view of a policy "
            "change catches up."
        ),
        min_value=0,
        max_value=3600,
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.enabled",
        env_var="LUCENT_SANDBOX_LIMITS_ENABLED",
        value_type="boolean",
        default=False,
        title="Enforce sandbox compute limits",
        section="Sandbox limits",
        description=(
            "Check configured monthly CPU-hour limits before creating a "
            "sandbox."
        ),
        help_text=(
            "This is the master switch for the whole feature. It defaults off, "
            "so an installation with no policy behaves exactly as before. With "
            "it on and no policy configured, creates are still unrestricted. "
            "Turning it off keeps every policy and grant intact but lets new "
            "sandboxes run unchecked."
        ),
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.enforcement_mode",
        env_var="LUCENT_SANDBOX_LIMITS_ENFORCEMENT_MODE",
        value_type="string",
        default="block_new",
        title="Overage behaviour",
        section="Sandbox limits",
        description=(
            "What happens when an organization reaches its monthly compute "
            "limit: stay off, warn only, block new sandboxes, or block and let "
            "the sweep reclaim running ones."
        ),
        help_text=(
            "The runtime value can relax a policy but not escalate one: 'off' "
            "silences enforcement, 'warn' caps everything at a warning, and "
            "otherwise each policy's own enforcement_mode wins. 'block_new' is "
            "the safe default once a policy exists."
        ),
        choices=("off", "warn", "block_new", "hard"),
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.warn_percent",
        env_var="LUCENT_SANDBOX_LIMITS_WARN_PERCENT",
        value_type="integer",
        default=80,
        title="Warning threshold (%)",
        section="Sandbox limits",
        description=(
            "Usage percentage at which a warning is emitted. A policy may "
            "override it; NULL on the policy defers to this value."
        ),
        min_value=1,
        max_value=100,
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.month_timezone",
        env_var="LUCENT_SANDBOX_LIMITS_MONTH_TIMEZONE",
        value_type="string",
        default="UTC",
        title="Month timezone",
        section="Sandbox limits",
        description=(
            "Timezone whose calendar month defines the default reset boundary."
        ),
        help_text=(
            "A policy may set its own timezone. The service validates the name "
            "against the system tzdata and rejects an unknown zone."
        ),
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.cache_ttl_seconds",
        env_var="LUCENT_SANDBOX_LIMITS_CACHE_TTL_SECONDS",
        value_type="integer",
        default=15,
        title="Policy cache lifetime (seconds)",
        section="Sandbox limits",
        description=(
            "How long resolved policy definitions are cached before being "
            "re-read. Consumption is always read live."
        ),
        help_text=(
            "Lower values make new or edited policies take effect sooner, at "
            "the cost of one extra query per create. The daemon runs in a "
            "separate process, so this also bounds how quickly its view of a "
            "policy change catches up."
        ),
        min_value=0,
        max_value=3600,
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.fail_closed",
        env_var="LUCENT_SANDBOX_LIMITS_FAIL_CLOSED",
        value_type="boolean",
        default=False,
        title="Refuse creates when the quota check fails",
        section="Sandbox limits",
        description=(
            "When on, a database or settings error during the admission check "
            "refuses the sandbox instead of allowing it."
        ),
        help_text=(
            "Admission is fail-open by default: a transient lookup error logs "
            "loudly and allows the create, because briefly exceeding a soft "
            "budget is better than losing work. Enable this only where a hard "
            "spend ceiling matters more than availability."
        ),
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.capacity_admission",
        env_var="LUCENT_SANDBOX_LIMITS_CAPACITY_ADMISSION",
        value_type="boolean",
        default=False,
        title="Count capacity in admission",
        section="Sandbox limits",
        description=(
            "Reserve headroom for a new sandbox's requested CPU when admitting "
            "it, rather than checking only the month-to-date total."
        ),
        help_text=(
            "Off by default. When on, admission may refuse a create even "
            "though month-to-date usage is still under the limit, because the "
            "new sandbox would immediately consume capacity."
        ),
    ),
    RuntimeSettingDefinition(
        key="sandbox_limits.sweep_seconds",
        env_var="LUCENT_SANDBOX_LIMITS_SWEEP_SECONDS",
        value_type="integer",
        default=60,
        title="Reconciliation sweep interval (seconds)",
        section="Sandbox limits",
        description=(
            "How often the sweep reconciles running sandboxes and closes stale "
            "usage rows."
        ),
        help_text=(
            "The sweep confirms which sandboxes are genuinely live; admission "
            "uses that confirmed set for in-flight accrual until the next "
            "run."
        ),
        min_value=10,
        max_value=3600,
    ),
    RuntimeSettingDefinition(
        key="chat.mcp_url",
        env_var="LUCENT_CHAT_MCP_URL",
        value_type="string",
        default="http://localhost:8766/mcp",
        title="Chat MCP URL",
        section="Chat",
        description="MCP server URL used by chat sessions for tool access.",
        control="url",
    ),
    RuntimeSettingDefinition(
        key="chat.timeout_seconds",
        env_var="LUCENT_CHAT_TIMEOUT",
        value_type="integer",
        default=300,
        title="Chat timeout",
        section="Chat",
        description="Maximum seconds a chat model call may run.",
        min_value=30,
    ),
    RuntimeSettingDefinition(
        key="chat.tool_approval_timeout_seconds",
        env_var="LUCENT_CHAT_TOOL_APPROVAL_TIMEOUT",
        value_type="integer",
        default=120,
        title="Tool approval wait",
        section="Chat",
        description=(
            "How long chat waits for a person to approve a tool call in "
            "approval mode."
        ),
        help_text=(
            "Applies only when a conversation asks before running tools. An "
            "unanswered prompt is treated as a refusal so the turn continues "
            "instead of hanging. Keep this below the chat timeout."
        ),
        min_value=10,
        max_value=900,
    ),
    RuntimeSettingDefinition(
        key="chat.ask_user_timeout_seconds",
        env_var="LUCENT_CHAT_ASK_USER_TIMEOUT",
        value_type="integer",
        default=240,
        title="Clarifying question wait",
        section="Chat",
        description="How long a chat question may wait for the person's answer.",
        help_text=(
            "When the wait expires the model is told nobody answered and is asked "
            "to proceed with a stated assumption. Keep this below the chat "
            "timeout, or the turn ends before the answer arrives."
        ),
        min_value=10,
        max_value=1800,
    ),
    RuntimeSettingDefinition(
        key="chat.session_experience_summary_enabled",
        env_var="LUCENT_SESSION_EXPERIENCE_SUMMARY_ENABLED",
        value_type="boolean",
        default=True,
        title="Session experience summaries",
        section="Chat",
        description="Capture meaningful chat sessions as experience memories.",
    ),
    RuntimeSettingDefinition(
        key="chat.session_experience_model",
        env_var="LUCENT_SESSION_EXPERIENCE_MODEL",
        value_type="string",
        default="",
        title="Session experience model",
        section="Chat",
        description="Optional model override for writing chat-session experience summaries.",
        help_text="Leave blank to use the chat/default model.",
        control="model",
        option_source="models",
        allow_empty=True,
    ),
    RuntimeSettingDefinition(
        key="chat.session_experience_timeout_seconds",
        env_var="LUCENT_SESSION_EXPERIENCE_TIMEOUT",
        value_type="integer",
        default=180,
        title="Session experience timeout",
        section="Chat",
        description="Maximum seconds for the session experience summary model call.",
        min_value=30,
    ),
    RuntimeSettingDefinition(
        key="chat.intro_summary_enabled",
        env_var="LUCENT_CHAT_INTRO_SUMMARY_ENABLED",
        value_type="boolean",
        default=False,
        title="Chat intro work summary",
        section="Chat",
        description="Replace the default chat intro with a model-generated summary of current tracked work.",
        help_text=(
            "When disabled — or whenever generation fails — the chat page falls "
            "back to the standard default introduction."
        ),
    ),
    RuntimeSettingDefinition(
        key="chat.intro_summary_model",
        env_var="LUCENT_CHAT_INTRO_SUMMARY_MODEL",
        value_type="string",
        default="",
        title="Chat intro summary model",
        section="Chat",
        description="Model used to generate the chat intro work summary.",
        help_text="Leave blank to use the chat/default model.",
        control="model",
        option_source="models",
        allow_empty=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.max_sessions",
        env_var="LUCENT_MAX_SESSIONS",
        value_type="integer",
        default=3,
        title="Max daemon sessions",
        section="Daemon",
        description="Maximum concurrent sub-agent sessions per daemon instance.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.interval_minutes",
        env_var="LUCENT_DAEMON_INTERVAL",
        value_type="integer",
        default=15,
        title="Daemon cognitive interval",
        section="Daemon",
        description="Minutes between daemon cognitive cycles.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.roles",
        env_var="LUCENT_DAEMON_ROLES",
        value_type="string",
        default="all",
        title="Daemon roles",
        section="Daemon",
        description=(
            "Enabled daemon loops: all, or comma-separated "
            "scheduler/controller/dispatcher. 'all' is the always-on set "
            "(scheduler + controller); the dispatcher role runs only in the "
            "ephemeral workers the controller spawns."
        ),
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.worker_min_warm",
        env_var="LUCENT_DAEMON_WORKER_MIN_WARM",
        value_type="integer",
        default=1,
        title="Warm workers per organization",
        section="Daemon",
        description=(
            "How many workers the controller keeps alive for this organization "
            "even with nothing queued. Defaults to 1, so work starts immediately "
            "instead of paying a cold start. Set 0 to scale execution to zero, or "
            "raise it for a larger standby pool. Workers above this floor exit "
            "when idle."
        ),
        min_value=0,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.worker_idle_seconds",
        env_var="LUCENT_DAEMON_WORKER_IDLE_SECONDS",
        value_type="integer",
        default=300,
        title="Worker idle exit",
        section="Daemon",
        description=(
            "Seconds a worker above the warm floor stays alive with no claimed "
            "work and no active session before it exits."
        ),
        min_value=30,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.worker_reconcile_seconds",
        env_var="LUCENT_DAEMON_WORKER_RECONCILE_SECONDS",
        value_type="integer",
        default=15,
        title="Controller reconcile interval",
        section="Daemon",
        description=(
            "Seconds between controller passes that decide how many workers each "
            "organization needs. Also the fallback when a task notification is missed."
        ),
        min_value=5,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.source_reload_enabled",
        env_var="LUCENT_DAEMON_SOURCE_RELOAD",
        value_type="boolean",
        default=False,
        title="Daemon source reload",
        section="Daemon",
        description="Restart daemon workers automatically when watched source files change.",
        help_text=(
            "Leave disabled for durable task execution. Enable only during local "
            "development when automatic source reload is required."
        ),
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.mcp_url",
        env_var="LUCENT_MCP_URL",
        value_type="string",
        default="http://localhost:8766/mcp",
        title="Daemon MCP URL",
        section="Daemon",
        description="MCP server URL used by daemon-run sessions.",
        requires_restart=True,
        control="url",
    ),
    RuntimeSettingDefinition(
        key="daemon.mcp_api_key",
        env_var="LUCENT_MCP_API_KEY",
        value_type="string",
        default="",
        title="Daemon MCP API key",
        section="Daemon",
        description="Fallback API key for daemon MCP access.",
        sensitive=True,
        editable=False,
        read_only_reason="Manage daemon API keys through the daemon bootstrap/API-key flow.",
    ),
    RuntimeSettingDefinition(
        key="daemon.allow_git_commit",
        env_var="LUCENT_ALLOW_GIT_COMMIT",
        value_type="boolean",
        default=False,
        title="Allow daemon git commits",
        section="Daemon",
        description="Let daemon task sessions create local git commits when a task requires it.",
        help_text=(
            "Keep off unless autonomous tasks are allowed to make durable "
            "repository commits."
        ),
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.allow_git_push",
        env_var="LUCENT_ALLOW_GIT_PUSH",
        value_type="boolean",
        default=False,
        title="Allow daemon git pushes",
        section="Daemon",
        description="Let daemon task sessions push committed changes to a remote repository.",
        help_text=(
            "Requires daemon git commits to be enabled too. Leave off unless tasks may publish "
            "changes to remotes without additional operator action."
        ),
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.stale_heartbeat_minutes",
        env_var="LUCENT_STALE_HEARTBEAT_MINUTES",
        value_type="integer",
        default=30,
        title="Stale daemon heartbeat minutes",
        section="Daemon",
        description="Minutes before a daemon heartbeat is considered stale.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.session_timeout_seconds",
        env_var="LUCENT_SESSION_TIMEOUT",
        value_type="integer",
        default=3600,
        title="Daemon session timeout",
        section="Daemon",
        description="Overall timeout in seconds for a daemon model session.",
        min_value=60,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.session_idle_timeout_seconds",
        env_var="LUCENT_SESSION_IDLE_TIMEOUT",
        value_type="integer",
        default=300,
        title="Daemon session idle timeout",
        section="Daemon",
        description="Idle timeout in seconds for daemon model sessions.",
        min_value=30,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="langchain.max_tool_rounds",
        env_var="LUCENT_LANGCHAIN_MAX_TOOL_ROUNDS",
        value_type="integer",
        default=0,
        title="LangChain maximum tool rounds",
        section="Models",
        description="Maximum consecutive LangChain tool-call rounds before the session is interrupted; 0 is unlimited.",
        help_text=(
            "Leave at 0 for unlimited tool workflows. Set a positive limit to interrupt "
            "looping models; exhaustion is recorded as a session interruption."
        ),
        min_value=0,
        max_value=1000,
    ),
    RuntimeSettingDefinition(
        key="daemon.max_result_length",
        env_var="LUCENT_MAX_RESULT_LENGTH",
        value_type="integer",
        default=8000,
        title="Max daemon result length",
        section="Daemon",
        description="Maximum characters stored from sub-agent results.",
        min_value=1000,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.watchdog_timeout_seconds",
        env_var="LUCENT_WATCHDOG_TIMEOUT",
        value_type="integer",
        default=3600,
        title="Daemon watchdog timeout seconds",
        section="Daemon",
        description="Seconds without daemon log activity before watchdog intervention.",
        min_value=60,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.dispatch_poll_seconds",
        env_var="LUCENT_DISPATCH_POLL_SECONDS",
        value_type="integer",
        default=60,
        title="Dispatch poll seconds",
        section="Daemon",
        description="How often the dispatcher polls if PostgreSQL LISTEN misses a signal.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.scheduler_check_seconds",
        env_var="LUCENT_SCHEDULER_CHECK_SECONDS",
        value_type="integer",
        default=60,
        title="Scheduler check seconds",
        section="Daemon",
        description="How often the daemon scheduler checks for due schedules.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.autonomic_interval_cycles",
        env_var="LUCENT_AUTONOMIC_INTERVAL",
        value_type="integer",
        default=8,
        title="Autonomic interval cycles",
        section="Daemon",
        description="Cognitive cycles between autonomic maintenance runs.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.learning_interval_cycles",
        env_var="LUCENT_LEARNING_INTERVAL",
        value_type="integer",
        default=16,
        title="Learning interval cycles",
        section="Daemon",
        description="Cognitive cycles between learning extraction runs.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.autonomic_minutes",
        env_var="LUCENT_AUTONOMIC_MINUTES",
        value_type="integer",
        default=120,
        title="Autonomic interval minutes",
        section="Daemon",
        description="Time-based interval for autonomic maintenance runs.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.learning_minutes",
        env_var="LUCENT_LEARNING_MINUTES",
        value_type="integer",
        default=240,
        title="Learning interval minutes",
        section="Daemon",
        description="Time-based interval for learning extraction runs.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.vitality_scoring_minutes",
        env_var="LUCENT_VITALITY_SCORING_MINUTES",
        value_type="integer",
        default=360,
        title="Vitality scoring minutes",
        section="Daemon",
        description="Interval for memory lifecycle vitality scoring.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.shadow_forget_scoring_minutes",
        env_var="LUCENT_SHADOW_FORGET_SCORING_MINUTES",
        value_type="integer",
        default=360,
        title="Shadow forget scoring minutes",
        section="Daemon",
        description="Interval for shadow-forgetting score computation.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.shadow_forget_offset_minutes",
        env_var="LUCENT_SHADOW_FORGET_OFFSET_MINUTES",
        value_type="integer",
        default=15,
        title="Shadow forget offset minutes",
        section="Daemon",
        description="Offset from vitality scoring before shadow-forgetting runs.",
        min_value=0,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="daemon.compression_minutes",
        env_var="LUCENT_COMPRESSION_MINUTES",
        value_type="integer",
        default=1440,
        title="Experience compression minutes",
        section="Daemon",
        description="Interval for daily experience memory compression.",
        min_value=1,
        requires_restart=True,
    ),
    RuntimeSettingDefinition(
        key="server.rate_limit_per_minute",
        env_var="LUCENT_RATE_LIMIT_PER_MINUTE",
        value_type="integer",
        default=100,
        title="API rate limit",
        section="Server",
        description="Default requests per minute per API key/IP bucket.",
        min_value=1,
    ),
    RuntimeSettingDefinition(
        key="server.login_rate_limit",
        env_var="LUCENT_LOGIN_RATE_LIMIT",
        value_type="integer",
        default=5,
        title="Login rate limit",
        section="Server",
        description="Failed login attempts per IP per minute before throttling.",
        min_value=1,
    ),
    RuntimeSettingDefinition(
        key="server.trusted_proxies",
        env_var="LUCENT_TRUSTED_PROXIES",
        value_type="string",
        default="",
        title="Trusted proxies",
        section="Server",
        description="Comma-separated proxy IPs/CIDRs trusted for X-Forwarded-For parsing.",
    ),
    RuntimeSettingDefinition(
        key="server.host",
        env_var="LUCENT_HOST",
        value_type="string",
        default="0.0.0.0",
        title="Server host",
        section="Bootstrap",
        description="Network interface the server binds to at process start.",
        editable=False,
        requires_restart=True,
        read_only_reason=(
            "This is needed before the database is available; configure it in "
            "environment."
        ),
    ),
    RuntimeSettingDefinition(
        key="server.port",
        env_var="LUCENT_PORT",
        value_type="integer",
        default=8766,
        title="Server port",
        section="Bootstrap",
        description="Port the server binds to at process start.",
        editable=False,
        requires_restart=True,
        read_only_reason=(
            "This is needed before the database is available; configure it in "
            "environment."
        ),
    ),
    RuntimeSettingDefinition(
        key="server.cors_origins",
        env_var="LUCENT_CORS_ORIGINS",
        value_type="string",
        default="",
        title="CORS origins",
        section="Bootstrap",
        description="Comma-separated browser origins allowed to call the API.",
        editable=False,
        requires_restart=True,
        read_only_reason="CORS middleware is built before DB settings are loaded.",
    ),
    RuntimeSettingDefinition(
        key="auth.provider",
        env_var="LUCENT_AUTH_PROVIDER",
        value_type="string",
        default="basic",
        title="Authentication provider",
        section="Authentication",
        description="Authentication backend used for sign-in.",
        choices=("basic", "api_key"),
        editable=False,
        requires_restart=True,
        read_only_reason="Authentication bootstrap must come from environment.",
    ),
    RuntimeSettingDefinition(
        key="auth.session_ttl_hours",
        env_var="LUCENT_SESSION_TTL_HOURS",
        value_type="integer",
        default=24,
        title="Session TTL hours",
        section="Authentication",
        description="Web session cookie lifetime in hours.",
        min_value=1,
        editable=False,
        requires_restart=True,
        read_only_reason="Session constants are initialized before DB settings are loaded.",
    ),
    RuntimeSettingDefinition(
        key="auth.secure_cookies",
        env_var="LUCENT_SECURE_COOKIES",
        value_type="boolean",
        default=True,
        title="Secure cookies",
        section="Authentication",
        description="Send session cookies only over HTTPS.",
        editable=False,
        requires_restart=True,
        read_only_reason=(
            "Cookie security is a bootstrap setting and should be "
            "environment-controlled."
        ),
    ),
    RuntimeSettingDefinition(
        key="deployment.mode",
        env_var="LUCENT_MODE",
        value_type="string",
        default="personal",
        title="Deployment mode",
        section="Bootstrap",
        description="Deployment mode: personal or team.",
        choices=("personal", "team"),
        editable=False,
        requires_restart=True,
        read_only_reason="Mode controls startup behavior and must come from environment.",
    ),
    RuntimeSettingDefinition(
        key="deployment.license_key",
        env_var="LUCENT_LICENSE_KEY",
        value_type="string",
        default="",
        title="License key",
        section="Bootstrap",
        description="License key for team mode.",
        sensitive=True,
        editable=False,
        requires_restart=True,
        read_only_reason="License material is not stored in runtime_settings.",
    ),
    RuntimeSettingDefinition(
        key="secrets.provider",
        env_var="LUCENT_SECRET_PROVIDER",
        value_type="string",
        default="auto",
        title="Secret provider",
        section="Secrets & credentials",
        description="Secret storage backend selected at startup.",
        choices=("auto", "builtin", "transit", "vault", "aws", "azure"),
        editable=False,
        requires_restart=True,
        read_only_reason="Secret-provider bootstrap must happen before DB settings are trusted.",
    ),
    RuntimeSettingDefinition(
        key="secrets.signing_secret",
        env_var="LUCENT_SIGNING_SECRET",
        value_type="string",
        default="",
        title="Signing secret override",
        section="Secrets & credentials",
        description="Optional HMAC signing secret override for cookies/impersonation.",
        sensitive=True,
        editable=False,
        read_only_reason="Secrets are managed by the secret provider, not runtime_settings.",
    ),
    RuntimeSettingDefinition(
        key="secrets.builtin_key",
        env_var="LUCENT_SECRET_KEY",
        value_type="string",
        default="",
        title="Builtin secret-provider key",
        section="Secrets & credentials",
        description="Encryption key for the builtin secret provider.",
        sensitive=True,
        editable=False,
        requires_restart=True,
        read_only_reason="Never persist encryption keys in runtime_settings.",
    ),
    RuntimeSettingDefinition(
        key="credentials.github_token",
        env_var="GITHUB_TOKEN",
        value_type="string",
        default="",
        title="GitHub token",
        section="Secrets & credentials",
        description="GitHub token used for Copilot SDK and GitHub integrations.",
        sensitive=True,
        editable=False,
        read_only_reason="Use Settings → Connections or the secret provider for credentials.",
    ),
    RuntimeSettingDefinition(
        key="credentials.openai_api_key",
        env_var="OPENAI_API_KEY",
        value_type="string",
        default="",
        title="OpenAI API key",
        section="Secrets & credentials",
        description="OpenAI API key for LangChain engine usage.",
        sensitive=True,
        editable=False,
        read_only_reason="Use Settings → Secrets/Connections for provider credentials.",
    ),
    RuntimeSettingDefinition(
        key="credentials.anthropic_api_key",
        env_var="ANTHROPIC_API_KEY",
        value_type="string",
        default="",
        title="Anthropic API key",
        section="Secrets & credentials",
        description="Anthropic API key for LangChain engine usage.",
        sensitive=True,
        editable=False,
        read_only_reason="Use Settings → Secrets/Connections for provider credentials.",
    ),
    RuntimeSettingDefinition(
        key="credentials.google_api_key",
        env_var="GOOGLE_API_KEY",
        value_type="string",
        default="",
        title="Google API key",
        section="Secrets & credentials",
        description="Google/Gemini API key for LangChain engine usage.",
        sensitive=True,
        editable=False,
        read_only_reason="Use Settings → Secrets/Connections for provider credentials.",
    ),
    RuntimeSettingDefinition(
        key="database.url",
        env_var="DATABASE_URL",
        value_type="string",
        default="",
        title="Database URL",
        section="Bootstrap",
        description="PostgreSQL connection URL used before settings can be loaded.",
        sensitive=True,
        editable=False,
        requires_restart=True,
        read_only_reason="Database bootstrap cannot be read from the database it connects to.",
    ),
    RuntimeSettingDefinition(
        key="database.postgres_user",
        env_var="POSTGRES_USER",
        value_type="string",
        default="lucent",
        title="Postgres user",
        section="Bootstrap",
        description="Docker Compose Postgres user.",
        editable=False,
        requires_restart=True,
        read_only_reason="Database container settings are managed outside the app.",
    ),
    RuntimeSettingDefinition(
        key="database.postgres_db",
        env_var="POSTGRES_DB",
        value_type="string",
        default="lucent",
        title="Postgres database",
        section="Bootstrap",
        description="Docker Compose Postgres database name.",
        editable=False,
        requires_restart=True,
        read_only_reason="Database container settings are managed outside the app.",
    ),
    RuntimeSettingDefinition(
        key="database.postgres_password",
        env_var="POSTGRES_PASSWORD",
        value_type="string",
        default="",
        title="Postgres password",
        section="Secrets & credentials",
        description="Docker Compose Postgres password.",
        sensitive=True,
        editable=False,
        read_only_reason="Database passwords are never stored in runtime_settings.",
    ),
    RuntimeSettingDefinition(
        key="database.daemon_password",
        env_var="DAEMON_DB_PASSWORD",
        value_type="string",
        default="",
        title="Daemon DB password",
        section="Secrets & credentials",
        description="Password for the least-privilege daemon database role.",
        sensitive=True,
        editable=False,
        read_only_reason="Database passwords are never stored in runtime_settings.",
    ),
)

_SETTING_DEFINITIONS_BY_KEY = {d.key: d for d in _RUNTIME_SETTING_DEFINITIONS}
_runtime_settings_by_org: dict[str, dict[str, Any]] = {}

# Instance-operator locks, cached per organization for **rendering only**.
#
# This is deliberately not the enforcement point. Enforcement lives in
# ``RuntimeSettingsRepository``, inside the same transaction as the write,
# because this cache is per-process: a lock applied through another replica or
# the ops console would be invisible here and the barrier would be advisory.
# The cache exists so the settings page can render a locked control as disabled
# without a second query per setting.
_runtime_setting_locks_by_org: dict[str, dict[str, dict[str, Any]]] = {}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def runtime_setting_definitions() -> list[RuntimeSettingDefinition]:
    """Return all safe runtime settings exposed to admins."""
    return list(_RUNTIME_SETTING_DEFINITIONS)


def get_runtime_setting_definition(key: str) -> RuntimeSettingDefinition | None:
    """Return the allowlist definition for ``key`` if it exists."""
    return _SETTING_DEFINITIONS_BY_KEY.get(key)


def _normalize_org_id(organization_id: Any | None) -> str | None:
    if organization_id is None:
        return None
    value = str(organization_id).strip()
    return value or None


def _current_organization_id() -> str | None:
    try:
        from lucent.auth import get_current_user

        user = get_current_user()
    except Exception:
        return None
    if not user:
        return None
    return _normalize_org_id(user.get("organization_id"))


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError("Enter true or false.")


def _coerce_runtime_value(
    definition: RuntimeSettingDefinition,
    raw: Any,
    *,
    clamp_bounds: bool = False,
) -> Any:
    if definition.value_type == "boolean":
        return _parse_bool(raw)
    if definition.value_type == "integer":
        if isinstance(raw, bool):
            raise ValueError("Enter a whole number.")
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("Enter a whole number.") from exc
    elif definition.value_type == "float":
        if isinstance(raw, bool):
            raise ValueError("Enter a number.")
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("Enter a number.") from exc
    elif definition.value_type == "string":
        value = str(raw)
    elif definition.value_type == "json":
        value = raw
    else:
        raise ValueError("Unsupported setting type.")

    if definition.value_type in {"integer", "float"}:
        if definition.min_value is not None and value < definition.min_value:
            if clamp_bounds:
                value = definition.min_value
            else:
                raise ValueError(f"Value must be at least {definition.min_value}.")
        if definition.max_value is not None and value > definition.max_value:
            if clamp_bounds:
                value = definition.max_value
            else:
                raise ValueError(f"Value must be at most {definition.max_value}.")

    if definition.choices and str(value) not in definition.choices:
        choices = ", ".join(definition.choices)
        if clamp_bounds:
            return definition.default
        raise ValueError(f"Value must be one of: {choices}.")

    return value


def validate_runtime_setting_value(key: str, raw: Any) -> Any:
    """Validate and coerce a user-provided runtime setting value."""
    definition = get_runtime_setting_definition(key)
    if not definition or not definition.editable:
        raise ValueError("Unknown or read-only setting.")
    return _coerce_runtime_value(definition, raw, clamp_bounds=False)


def validate_runtime_setting_semantics(
    key: str,
    value: Any,
    option_sets: dict[str, list[dict[str, Any]]],
) -> None:
    """Validate semantic controls and dynamic options after primitive coercion."""
    definition = get_runtime_setting_definition(key)
    if not definition:
        return
    if definition.control == "url":
        parsed = urlparse(str(value))
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Enter a complete HTTP or HTTPS URL.")
    if not definition.option_source:
        return
    if definition.allow_empty and value == "":
        return
    valid_values = {
        str(option["value"])
        for option in option_sets.get(definition.option_source, [])
        if option.get("value") is not None and not option.get("unavailable", False)
    }
    if str(value) not in valid_values:
        source_label = definition.option_source.replace("_", " ")
        raise ValueError(f"Select an available value from {source_label}.")


def _fallback_value(definition: RuntimeSettingDefinition) -> tuple[Any, RuntimeSettingSource]:
    raw = os.environ.get(definition.env_var)
    if raw is None:
        return definition.default, "default"
    try:
        return _coerce_runtime_value(definition, raw, clamp_bounds=True), "environment"
    except ValueError:
        return definition.default, "default"


def _org_cache(organization_id: Any | None = None) -> tuple[str | None, dict[str, Any]]:
    org_id = _normalize_org_id(organization_id) or _current_organization_id()
    if not org_id and len(_runtime_settings_by_org) == 1:
        org_id = next(iter(_runtime_settings_by_org))
    if not org_id:
        return None, {}
    return org_id, _runtime_settings_by_org.get(org_id, {})


def get_runtime_setting(
    key: str,
    *,
    organization_id: Any | None = None,
) -> Any:
    """Return a setting value using DB → env → default precedence."""
    definition = get_runtime_setting_definition(key)
    if not definition:
        raise KeyError(f"Unknown runtime setting: {key}")
    _org_id, cached = _org_cache(organization_id)
    if key in cached:
        try:
            return _coerce_runtime_value(definition, cached[key], clamp_bounds=True)
        except ValueError:
            pass
    value, _source = _fallback_value(definition)
    return value


def get_runtime_setting_source(
    key: str,
    *,
    organization_id: Any | None = None,
) -> RuntimeSettingSource:
    """Return which source currently supplies ``key``."""
    definition = get_runtime_setting_definition(key)
    if not definition:
        raise KeyError(f"Unknown runtime setting: {key}")
    _org_id, cached = _org_cache(organization_id)
    if key in cached:
        return "database"
    _value, source = _fallback_value(definition)
    return source


def set_runtime_setting_cache(
    organization_id: Any,
    key: str,
    value: Any,
) -> None:
    """Update the in-process DB settings cache for one setting."""
    definition = get_runtime_setting_definition(key)
    if not definition:
        return
    org_id = _normalize_org_id(organization_id)
    if not org_id:
        return
    _runtime_settings_by_org.setdefault(org_id, {})[key] = _coerce_runtime_value(
        definition,
        value,
        clamp_bounds=True,
    )


def clear_runtime_setting_cache(organization_id: Any | None = None, key: str | None = None) -> None:
    """Clear cached DB setting values.

    With no arguments the entire cache is cleared. Passing only an org clears
    that org. Passing both org and key clears one setting so env/default
    fallback is used immediately in this process.
    """
    org_id = _normalize_org_id(organization_id)
    if not org_id:
        _runtime_settings_by_org.clear()
        _runtime_setting_locks_by_org.clear()
        return
    if key is None:
        _runtime_settings_by_org.pop(org_id, None)
        _runtime_setting_locks_by_org.pop(org_id, None)
        return
    values = _runtime_settings_by_org.get(org_id)
    if values is not None:
        values.pop(key, None)
        if not values:
            _runtime_settings_by_org.pop(org_id, None)


async def load_runtime_settings_from_db(
    pool: Any,
    organization_id: Any | None = None,
) -> None:
    """Load DB-backed settings into the in-process cache.

    Startup calls this after migrations. Web settings updates adjust the cache
    directly so the current process sees changes immediately.
    """
    from lucent.db.runtime_settings import RuntimeSettingsRepository

    repo = RuntimeSettingsRepository(pool)
    rows = await repo.list_settings(organization_id=organization_id)

    if organization_id is not None:
        clear_runtime_setting_cache(organization_id)
    else:
        clear_runtime_setting_cache()

    for row in rows:
        key = row.get("key")
        if key not in _SETTING_DEFINITIONS_BY_KEY:
            continue
        set_runtime_setting_cache(row.get("organization_id"), key, row.get("value"))

    await load_runtime_setting_locks_from_db(
        pool, organization_id=organization_id, repo=repo
    )


async def load_runtime_setting_locks_from_db(
    pool: Any,
    organization_id: Any | None = None,
    *,
    repo: Any | None = None,
) -> None:
    """Refresh the render-only lock cache, mirroring the settings load scope.

    Locks are not settings and do not affect effective values, so a failure to
    read them must never break a settings load: a page without lock badges is
    degraded, but the write barrier in the repository still holds.
    """
    from lucent.db.runtime_settings import RuntimeSettingsRepository

    try:
        rows = await (repo or RuntimeSettingsRepository(pool)).list_locks(
            organization_id=organization_id
        )
    except Exception:  # noqa: BLE001 — rendering aid only; enforcement is elsewhere
        logger.debug("Failed to load runtime setting locks", exc_info=True)
        return

    if organization_id is not None:
        normalized = _normalize_org_id(organization_id)
        if normalized:
            _runtime_setting_locks_by_org.pop(normalized, None)
    else:
        _runtime_setting_locks_by_org.clear()

    for row in rows:
        org_id = _normalize_org_id(row.get("organization_id"))
        key = row.get("key")
        if not org_id or not key:
            continue
        _runtime_setting_locks_by_org.setdefault(org_id, {})[key] = {
            "reason": row.get("reason") or "",
            "locked_by": row.get("locked_by"),
            "locked_by_name": row.get("locked_by_name"),
            "locked_by_email": row.get("locked_by_email"),
            "locked_at": row.get("locked_at"),
        }


def runtime_setting_locks(
    organization_id: Any | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the cached locks for one organization, keyed by setting key."""
    org_id, _cached = _org_cache(organization_id)
    if not org_id:
        return {}
    return dict(_runtime_setting_locks_by_org.get(org_id, {}))


def get_runtime_setting_lock(
    key: str,
    *,
    organization_id: Any | None = None,
) -> dict[str, Any] | None:
    """Return the cached lock for one setting, or ``None`` when it is editable."""
    return runtime_setting_locks(organization_id).get(key)


def set_runtime_setting_lock_cache(
    organization_id: Any,
    key: str,
    lock: dict[str, Any] | None,
) -> None:
    """Update the render-only lock cache after an operator lock/unlock."""
    org_id = _normalize_org_id(organization_id)
    if not org_id:
        return
    if lock is None:
        values = _runtime_setting_locks_by_org.get(org_id)
        if values is not None:
            values.pop(key, None)
            if not values:
                _runtime_setting_locks_by_org.pop(org_id, None)
        return
    _runtime_setting_locks_by_org.setdefault(org_id, {})[key] = dict(lock)


def _setting_control_type(definition: RuntimeSettingDefinition) -> str:
    if definition.control != "auto":
        return definition.control
    if definition.choices:
        return "select"
    if definition.value_type == "boolean":
        return "toggle"
    if definition.value_type in {"integer", "float"}:
        return "number"
    return "text"


def _choice_label(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").title()


def _setting_options(
    definition: RuntimeSettingDefinition,
    value: Any,
    option_sets: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    if definition.option_source:
        options = [dict(option) for option in option_sets.get(definition.option_source, [])]
    elif definition.choices:
        options = [
            {"value": choice, "label": _choice_label(choice)}
            for choice in definition.choices
        ]

    if definition.allow_empty:
        options.insert(0, {"value": "", "label": "Use automatic/default selection"})

    string_value = str(value)
    option_missing = all(
        str(option.get("value")) != string_value for option in options
    )
    if string_value and options and option_missing:
        options.insert(
            0,
            {
                "value": string_value,
                "label": f"{string_value} (currently unavailable)",
                "unavailable": True,
            },
        )
    return options


def runtime_setting_snapshots(
    organization_id: Any,
    *,
    option_sets: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Return UI-friendly setting snapshots for one organization."""
    snapshots: list[dict[str, Any]] = []
    resolved_option_sets = option_sets or {}
    org_id, cached = _org_cache(organization_id)
    locks = _runtime_setting_locks_by_org.get(org_id, {}) if org_id else {}
    for definition in _RUNTIME_SETTING_DEFINITIONS:
        value = get_runtime_setting(definition.key, organization_id=org_id)
        source = get_runtime_setting_source(definition.key, organization_id=org_id)
        env_raw = os.environ.get(definition.env_var)
        lock = locks.get(definition.key)
        snapshots.append(
            {
                "definition": definition,
                "value": value,
                "display_value": _display_value(definition, value),
                "form_value": _format_form_value(value),
                "source": source,
                "db_value": cached.get(definition.key),
                "env_var_set": env_raw is not None,
                "env_raw": "***" if definition.sensitive and env_raw else env_raw,
                "default_value": definition.default,
                "default_display": _display_value(definition, definition.default),
                "control_type": _setting_control_type(definition),
                "options": _setting_options(definition, value, resolved_option_sets),
                # ``locked`` is what the settings UI branches on; ``lock`` carries
                # the operator's explanation so the page can say why a control is
                # disabled instead of silently rendering a dead form.
                "locked": lock is not None,
                "lock": lock,
            }
        )
    return snapshots


def runtime_settings_by_section(
    organization_id: Any,
    *,
    option_sets: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return setting snapshots grouped by display section."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for snapshot in runtime_setting_snapshots(organization_id, option_sets=option_sets):
        section = snapshot["definition"].section
        grouped.setdefault(section, []).append(snapshot)
    return grouped


def _format_form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _display_value(definition: RuntimeSettingDefinition, value: Any) -> str:
    if definition.sensitive:
        return "Configured (hidden)" if value else "Not configured"
    if definition.value_type == "boolean":
        return "Enabled" if value else "Disabled"
    if value == "":
        return "Not set"
    return str(value)


def _setting_string(key: str, *, organization_id: Any | None = None) -> str:
    return str(get_runtime_setting(key, organization_id=organization_id)).strip()


def _setting_int(key: str, *, organization_id: Any | None = None) -> int:
    return int(get_runtime_setting(key, organization_id=organization_id))


def _setting_bool(key: str, *, organization_id: Any | None = None) -> bool:
    return bool(get_runtime_setting(key, organization_id=organization_id))


def _setting_float(key: str, *, organization_id: Any | None = None) -> float:
    return float(get_runtime_setting(key, organization_id=organization_id))


def default_model_id(*, organization_id: Any | None = None) -> str | None:
    """Deployment/admin-selected default model, or None when unset."""
    return _setting_string("models.default_model", organization_id=organization_id) or None


def chat_model_id(*, organization_id: Any | None = None) -> str | None:
    """Preferred chat model, or None when chat should use the default model."""
    return _setting_string("models.chat_model", organization_id=organization_id) or None


def daemon_model_id(*, organization_id: Any | None = None) -> str | None:
    """Preferred daemon model, or None when daemon should use the default model."""
    return _setting_string("models.daemon_model", organization_id=organization_id) or None


def llm_engine_name(*, organization_id: Any | None = None) -> str:
    """Configured default LLM engine name."""
    return _setting_string("models.llm_engine", organization_id=organization_id).lower()


def engine_auto_route(*, organization_id: Any | None = None) -> bool:
    """Whether code/agentic work auto-routes to a coding-agent engine."""
    return _setting_bool("models.engine_auto_route", organization_id=organization_id)


def model_validation_mode(*, organization_id: Any | None = None) -> str:
    """Model validation mode: strict or lenient."""
    return _setting_string("models.validation_mode", organization_id=organization_id).lower()


def token_limits_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether pre-request token-limit enforcement is active."""
    return _setting_bool("token_limits.enabled", organization_id=organization_id)


def token_limits_cache_ttl_seconds(*, organization_id: Any | None = None) -> int:
    """How long token-limit policy definitions are cached."""
    return _setting_int("token_limits.cache_ttl_seconds", organization_id=organization_id)


def sandbox_limits_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether pre-create sandbox compute-limit enforcement is active."""
    return _setting_bool("sandbox_limits.enabled", organization_id=organization_id)


def sandbox_limits_enforcement_mode(*, organization_id: Any | None = None) -> str:
    """Deployment-wide overage behaviour for sandbox compute limits."""
    return _setting_string(
        "sandbox_limits.enforcement_mode", organization_id=organization_id
    ).lower()


def sandbox_limits_warn_percent(*, organization_id: Any | None = None) -> int:
    """Default usage percentage at which a sandbox quota warning is emitted."""
    return _setting_int("sandbox_limits.warn_percent", organization_id=organization_id)


def sandbox_limits_month_timezone(*, organization_id: Any | None = None) -> str:
    """Default timezone for the calendar-month quota boundary."""
    return _setting_string(
        "sandbox_limits.month_timezone", organization_id=organization_id
    ) or "UTC"


def sandbox_limits_cache_ttl_seconds(*, organization_id: Any | None = None) -> int:
    """How long sandbox-quota policy definitions are cached."""
    return _setting_int(
        "sandbox_limits.cache_ttl_seconds", organization_id=organization_id
    )


def sandbox_limits_fail_closed(*, organization_id: Any | None = None) -> bool:
    """Whether a failed quota check refuses a sandbox instead of allowing it."""
    return _setting_bool("sandbox_limits.fail_closed", organization_id=organization_id)


def sandbox_limits_capacity_admission(*, organization_id: Any | None = None) -> bool:
    """Whether a new sandbox's requested CPU counts against admission."""
    return _setting_bool(
        "sandbox_limits.capacity_admission", organization_id=organization_id
    )


def sandbox_limits_sweep_seconds(*, organization_id: Any | None = None) -> int:
    """How often the sandbox usage reconciliation sweep runs."""
    return _setting_int(
        "sandbox_limits.sweep_seconds", organization_id=organization_id
    )


def chat_mcp_url(*, organization_id: Any | None = None) -> str:
    """MCP URL used by chat sessions."""
    return _setting_string("chat.mcp_url", organization_id=organization_id)


def chat_timeout_seconds(*, organization_id: Any | None = None) -> int:
    """Maximum runtime for chat model sessions."""
    return _setting_int("chat.timeout_seconds", organization_id=organization_id)


def chat_tool_approval_timeout_seconds(*, organization_id: Any | None = None) -> int:
    """How long chat waits for a person to approve a tool call."""
    return _setting_int(
        "chat.tool_approval_timeout_seconds", organization_id=organization_id
    )


def chat_ask_user_timeout_seconds(*, organization_id: Any | None = None) -> int:
    """How long a chat clarifying question may wait for an answer."""
    return _setting_int("chat.ask_user_timeout_seconds", organization_id=organization_id)


def session_experience_summary_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether meaningful chat sessions should be captured as experience memories."""
    return _setting_bool(
        "chat.session_experience_summary_enabled",
        organization_id=organization_id,
    )


def session_experience_model_id(*, organization_id: Any | None = None) -> str | None:
    """Model override for chat-session experience summaries, or None."""
    return _setting_string("chat.session_experience_model", organization_id=organization_id) or None


def session_experience_timeout_seconds(*, organization_id: Any | None = None) -> int:
    """Maximum runtime for session-experience summary model calls."""
    return _setting_int(
        "chat.session_experience_timeout_seconds",
        organization_id=organization_id,
    )


def chat_intro_summary_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether the chat page should show a model-generated work-summary intro."""
    return _setting_bool(
        "chat.intro_summary_enabled",
        organization_id=organization_id,
    )


def chat_intro_summary_model_id(*, organization_id: Any | None = None) -> str | None:
    """Model for chat intro work summaries, or None for the default model."""
    return _setting_string("chat.intro_summary_model", organization_id=organization_id) or None


def daemon_max_sessions(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.max_sessions", organization_id=organization_id)


def daemon_interval_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.interval_minutes", organization_id=organization_id)


def daemon_roles(*, organization_id: Any | None = None) -> str:
    return _setting_string("daemon.roles", organization_id=organization_id)


def daemon_worker_min_warm(*, organization_id: Any | None = None) -> int:
    """Workers the controller keeps alive for an org regardless of queue depth."""
    return _setting_int("daemon.worker_min_warm", organization_id=organization_id)


def daemon_worker_idle_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.worker_idle_seconds", organization_id=organization_id)


def daemon_worker_reconcile_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.worker_reconcile_seconds", organization_id=organization_id)


def daemon_source_reload_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether the daemon should restart itself when watched source files change."""
    return _setting_bool("daemon.source_reload_enabled", organization_id=organization_id)


def daemon_mcp_url(*, organization_id: Any | None = None) -> str:
    return _setting_string("daemon.mcp_url", organization_id=organization_id)


def daemon_mcp_api_key(*, organization_id: Any | None = None) -> str:
    return _setting_string("daemon.mcp_api_key", organization_id=organization_id)


def daemon_stale_heartbeat_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.stale_heartbeat_minutes", organization_id=organization_id)


def daemon_session_timeout_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.session_timeout_seconds", organization_id=organization_id)


def daemon_session_idle_timeout_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.session_idle_timeout_seconds", organization_id=organization_id)


def langchain_max_tool_rounds(*, organization_id: Any | None = None) -> int:
    """Tool-call cap for one LangChain session; zero means unlimited."""
    return _setting_int("langchain.max_tool_rounds", organization_id=organization_id)


def daemon_max_result_length(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.max_result_length", organization_id=organization_id)


def daemon_watchdog_timeout_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.watchdog_timeout_seconds", organization_id=organization_id)


def daemon_dispatch_poll_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.dispatch_poll_seconds", organization_id=organization_id)


def daemon_scheduler_check_seconds(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.scheduler_check_seconds", organization_id=organization_id)


def daemon_autonomic_interval_cycles(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.autonomic_interval_cycles", organization_id=organization_id)


def daemon_learning_interval_cycles(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.learning_interval_cycles", organization_id=organization_id)


def daemon_autonomic_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.autonomic_minutes", organization_id=organization_id)


def daemon_learning_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.learning_minutes", organization_id=organization_id)


def daemon_vitality_scoring_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.vitality_scoring_minutes", organization_id=organization_id)


def daemon_shadow_forget_scoring_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.shadow_forget_scoring_minutes", organization_id=organization_id)


def daemon_shadow_forget_offset_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.shadow_forget_offset_minutes", organization_id=organization_id)


def daemon_compression_minutes(*, organization_id: Any | None = None) -> int:
    return _setting_int("daemon.compression_minutes", organization_id=organization_id)


def daemon_git_commit_allowed(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("daemon.allow_git_commit", organization_id=organization_id)


def daemon_git_push_allowed(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("daemon.allow_git_push", organization_id=organization_id)


def api_rate_limit_per_minute(*, organization_id: Any | None = None) -> int:
    return _setting_int("server.rate_limit_per_minute", organization_id=organization_id)


def login_rate_limit(*, organization_id: Any | None = None) -> int:
    return _setting_int("server.login_rate_limit", organization_id=organization_id)


def trusted_proxies(*, organization_id: Any | None = None) -> str:
    return _setting_string("server.trusted_proxies", organization_id=organization_id)


def github_token(*, organization_id: Any | None = None) -> str:
    return _setting_string("credentials.github_token", organization_id=organization_id)


def completion_human_approval_required(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("requests.require_completion_approval", organization_id=organization_id)


def request_review_model_id(*, organization_id: Any | None = None) -> str | None:
    return _setting_string("requests.review_model", organization_id=organization_id) or None


def request_review_agent_type(*, organization_id: Any | None = None) -> str:
    return _setting_string("requests.review_agent_type", organization_id=organization_id)


def request_review_fallback_agent_type(*, organization_id: Any | None = None) -> str:
    return _setting_string("requests.review_fallback_agent_type", organization_id=organization_id)


def decision_gate_enabled(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("requests.decision_gate_enabled", organization_id=organization_id)


def decision_gate_model_id(*, organization_id: Any | None = None) -> str | None:
    return _setting_string("requests.decision_gate_model", organization_id=organization_id) or None


def decision_gate_threshold(*, organization_id: Any | None = None) -> float:
    return float(
        get_runtime_setting(
            "requests.decision_gate_threshold",
            organization_id=organization_id,
        )
    )


def fusion_best_of_n_enabled(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("fusion.best_of_n_enabled", organization_id=organization_id)


def fusion_synthesis_enabled(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("fusion.synthesis_enabled", organization_id=organization_id)


def fusion_refine_loop_enabled(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("fusion.refine_loop_enabled", organization_id=organization_id)


def fusion_max_candidates(*, organization_id: Any | None = None) -> int:
    """Candidate cap for fusion configs; clamped to the definition's bounds."""
    value = _setting_int("fusion.max_candidates", organization_id=organization_id)
    return max(2, min(8, value))


def fusion_arbiter_model_id(*, organization_id: Any | None = None) -> str | None:
    return _setting_string("fusion.arbiter_model", organization_id=organization_id) or None


def auto_selection_enabled(*, organization_id: Any | None = None) -> bool:
    return _setting_bool("models.auto_selection_enabled", organization_id=organization_id)


def auto_selection_model_id(*, organization_id: Any | None = None) -> str | None:
    return _setting_string("models.auto_selection_model", organization_id=organization_id) or None


def auto_selection_confidence(*, organization_id: Any | None = None) -> float:
    return _setting_float(
        "models.auto_selection_confidence",
        organization_id=organization_id,
    )


def shadow_forget_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether shadow forgetting sidecar reads/writes are enabled."""
    return bool(
        get_runtime_setting(
            "memory.shadow_forget_enabled",
            organization_id=organization_id,
        )
    )


def search_vitality_boost_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether search ranking includes the vitality boost term."""
    return bool(
        get_runtime_setting(
            "memory.search_vitality_boost_enabled",
            organization_id=organization_id,
        )
    )


def search_exclude_archived_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether search excludes ``archived``/``forgotten`` lifecycle stages by default.

    Phase-2 M9 rollout flag, mirroring ``LUCENT_SEARCH_VITALITY_BOOST_ENABLED``.

    - Off (default): the search SQL is byte-identical to the pre-M9 baseline —
      ``include_archived`` is accepted on the API surface but has no effect on
      the emitted query, so production behavior is unchanged until an operator
      opts in.
    - On: queries with ``include_archived=False`` (the default) get a
      ``lifecycle_stage NOT IN ('archived', 'forgotten')`` WHERE-clause
      addition. ``include_archived=True`` callers continue to see all rows.
    """
    return bool(
        get_runtime_setting(
            "memory.search_exclude_archived_enabled",
            organization_id=organization_id,
        )
    )


def search_vector_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether memory writes compute and store a semantic embedding.

    Rollout flag: when off, writes leave ``embedding`` NULL (the memory is
    still saved) and the query path keeps its lexical ranking.
    """
    return bool(
        get_runtime_setting(
            "memory.search_vector_enabled",
            organization_id=organization_id,
        )
    )


def memory_embedding_model(*, organization_id: Any | None = None) -> str:
    """fastembed model name used to produce memory embeddings."""
    return _setting_string("memory.embedding_model", organization_id=organization_id)


def memory_embedding_cache_dir(*, organization_id: Any | None = None) -> str:
    """Directory holding the pre-downloaded embedding model files."""
    return _setting_string("memory.embedding_cache_dir", organization_id=organization_id)


def memory_embedding_batch_size(*, organization_id: Any | None = None) -> int:
    """Maximum number of texts encoded per model call during backfill."""
    return _setting_int("memory.embedding_batch_size", organization_id=organization_id)


def search_vitality_boost_alpha(*, organization_id: Any | None = None) -> float:
    """Weight for vitality contribution in ranked memory search."""
    return float(
        get_runtime_setting(
            "memory.search_vitality_boost_alpha",
            organization_id=organization_id,
        )
    )


def search_vitality_boost_log_sample_rate(*, organization_id: Any | None = None) -> float:
    """Sampling rate (0.0–1.0) for emitting legacy-vs-boosted top-N comparison logs.

    Phase-2 observability hook: when the vitality boost flag is enabled, a
    fraction of search calls additionally run the legacy ranking and emit a
    structured JSON log line comparing the top-N results. Defaults to ``0.0``
    (disabled) so production is unaffected unless an operator opts in.
    """
    return float(
        get_runtime_setting(
            "memory.search_vitality_boost_log_sample_rate",
            organization_id=organization_id,
        )
    )


def search_vitality_boost_log_top_n(*, organization_id: Any | None = None) -> int:
    """How many ranked results to compare in the boost-vs-legacy log line."""
    return int(
        get_runtime_setting(
            "memory.search_vitality_boost_log_top_n",
            organization_id=organization_id,
        )
    )


def message_inject_min_similarity(*, organization_id: Any | None = None) -> float:
    """Injection-layer similarity threshold for proactive message injection.

    Message-pipeline design §4: applied client-side in the hook to each
    search result's ``similarity_score`` — the search API stays untouched.
    Default 0.30 sits ~2.5x above the empirical noise band (0.106-0.120) and
    comfortably below genuine signal (0.52-0.57).
    """
    return float(
        get_runtime_setting(
            "memory.inject_min_similarity",
            organization_id=organization_id,
        )
    )


def message_inject_max_score_drop(*, organization_id: Any | None = None) -> float:
    """Largest allowed score gap from a query window's best result."""
    return float(
        get_runtime_setting(
            "memory.inject_max_score_drop",
            organization_id=organization_id,
        )
    )


def message_inject_max_terms(*, organization_id: Any | None = None) -> int:
    """Maximum terms extracted from a user message for proactive injection."""
    return int(
        get_runtime_setting(
            "memory.inject_max_terms",
            organization_id=organization_id,
        )
    )


def message_inject_max_queries(*, organization_id: Any | None = None) -> int:
    """Maximum bounded memory searches for one message injection pass."""
    return int(
        get_runtime_setting(
            "memory.inject_max_queries",
            organization_id=organization_id,
        )
    )


def message_inject_followup_query_terms(*, organization_id: Any | None = None) -> int:
    """Terms per follow-up search window for a long user message."""
    return int(
        get_runtime_setting(
            "memory.inject_followup_query_terms",
            organization_id=organization_id,
        )
    )


def message_inject_max_memories(*, organization_id: Any | None = None) -> int:
    """Maximum memories injected per user message by the injection pipeline."""
    return int(
        get_runtime_setting(
            "memory.inject_max_memories",
            organization_id=organization_id,
        )
    )


def message_inject_decision_gate_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether injected memories are screened by a decision-class model.

    Runs after the similarity filters and before the injection cap so the
    decision model judges only candidates that already passed scoring.
    """
    return _setting_bool(
        "memory.inject_decision_gate_enabled",
        organization_id=organization_id,
    )


def message_inject_decision_gate_model_id(*, organization_id: Any | None = None) -> str | None:
    """Decision-class model used by the message injection gate (None = auto)."""
    return (
        _setting_string(
            "memory.inject_decision_gate_model",
            organization_id=organization_id,
        )
        or None
    )


def message_inject_decision_gate_threshold(*, organization_id: Any | None = None) -> float:
    """Minimum relevance probability for an injected memory to survive."""
    return float(
        get_runtime_setting(
            "memory.inject_decision_gate_threshold",
            organization_id=organization_id,
        )
    )


def message_inject_decision_gate_timeout_seconds(
    *, organization_id: Any | None = None
) -> float:
    """Latency budget for the inline decision-model screen.

    This gate runs before the model answers the user, so its timeout is a
    responsiveness budget: exceeding it falls back to injecting the pre-gate
    candidates unfiltered. It must cover a cold model load plus inference, or
    the first turn after the model is evicted silently loses filtering.
    """
    try:
        value = int(
            get_runtime_setting(
                "memory.inject_decision_gate_timeout_seconds",
                organization_id=organization_id,
            )
        )
    except (TypeError, ValueError):
        return 25.0
    return float(max(1, min(value, 120)))


def project_context_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether chats file into a project inject that project's context."""
    return bool(
        get_runtime_setting(
            "projects.context_enabled",
            organization_id=organization_id,
        )
    )


def max_bytes_per_file(*, organization_id: Any | None = None) -> int:
    """Largest single upload or revision a user file may store, in bytes."""
    return _setting_int("files.max_bytes_per_file", organization_id=organization_id)


def max_bytes_per_user(*, organization_id: Any | None = None) -> int:
    """Total bytes one user may store across all retained file revisions.

    Deleted files keep counting until ``file_soft_delete_retention_days``.
    """
    return _setting_int("files.max_bytes_per_user", organization_id=organization_id)


def max_bytes_per_org(*, organization_id: Any | None = None) -> int:
    """Total bytes one organization may store across all retained revisions.

    Deleted files keep counting until ``file_soft_delete_retention_days``.
    """
    return _setting_int("files.max_bytes_per_org", organization_id=organization_id)


def file_soft_delete_retention_days(*, organization_id: Any | None = None) -> int:
    """Days deleted file bytes remain counted against quota.

    This must match the storage provider's configured soft-delete retention
    (the Terraform ``storage_soft_delete_retention_days`` variable defaults to
    the same 7 days).
    """
    return _setting_int(
        "files.soft_delete_retention_days", organization_id=organization_id
    )


def daemon_auto_approve_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether daemon/cognitive requests bypass human approval."""
    return bool(
        get_runtime_setting(
            "requests.daemon_auto_approve",
            organization_id=organization_id,
        )
    )


def managed_tool_admin_approval_required(*, organization_id: Any | None = None) -> bool:
    """Whether managed tools need final administrative approval after owner approval."""
    return bool(
        get_runtime_setting(
            "definitions.require_admin_approval_for_managed_tools",
            organization_id=organization_id,
        )
    )


def sandboxes_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether this organization may provision task or managed-tool sandboxes."""
    return bool(
        get_runtime_setting(
            "features.sandboxes_enabled",
            organization_id=organization_id,
        )
    )


def custom_tooling_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether sandbox-backed custom managed tools may execute in this organization."""
    return sandboxes_enabled(organization_id=organization_id)


def hook_admin_approval_required(*, organization_id: Any | None = None) -> bool:
    """Whether hooks need final administrative approval after owner approval."""
    return bool(
        get_runtime_setting(
            "definitions.require_admin_approval_for_hooks",
            organization_id=organization_id,
        )
    )


def post_completion_review_enabled(*, organization_id: Any | None = None) -> bool:
    """Whether completed requests go through the automatic review step."""
    skip_review = bool(
        get_runtime_setting(
            "requests.skip_post_completion_review",
            organization_id=organization_id,
        )
    )
    return not skip_review
