"""LLM hook runtime.

Hooks are Lucent's agent middleware layer: approved definitions that can observe
model/tool events and inject extra context. Built-in/declarative hooks can look
up memory or inject static context; command hooks run approved shell commands or
scripts out-of-process with timeout/output limits and receive the hook event as
JSON on stdin.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from lucent import settings as runtime_settings
from lucent.llm.decision import resolve_decision_model_id
from lucent.llm.memory_injection_gate import (
    MEMORY_INJECT_DECISION_MAX_QUESTIONS,
    build_gate_state,
    run_injection_gate,
)

logger = logging.getLogger(__name__)

FILE_ARGUMENT_KEYS = frozenset({
    "file",
    "filepath",
    "file_path",
    "filename",
    "path",
    "pathspec",
    "uri",
    "url",
    "absolute_path",
    "relative_path",
    "target_path",
    "target_paths",
    "include_pattern",
    "includepattern",
    "query",
})

# Design §3.4/§6.3: the message-phase pipeline queries this hook's own
# ``search_memories_full`` calls, so its query strings must not re-trigger
# lexical file extraction (defect 6 of the hook-pipeline catalog).
FILE_ARGUMENT_KEYS = frozenset(FILE_ARGUMENT_KEYS - {"query"})

MAX_FILE_REFERENCES = 8

FILE_TOOL_HINTS = (
    "file",
    "read",
    "edit",
    "write",
    "grep",
    "search",
    "open",
    "notebook",
)

DEFAULT_FILE_MEMORY_HOOK: dict[str, Any] = {
    "name": "file-memory-lookup",
    "description": "Inject memories relevant to files referenced by tool calls.",
    "trigger_event": "tool_call",
    "action_type": "memory_lookup",
    "content": "",
    "config": {
        "tool_names": ["*"],
        "max_memories": 3,
        "memory_type": "technical",
        "include_archived": False,
    },
}

LEGACY_TOOL_CALL_EVENT = "tool_call"
BEFORE_TOOL_CALL = "before_tool_call"
AFTER_TOOL_CALL = "after_tool_call"
BEFORE_MODEL_CALL = "before_model_call"
AFTER_MODEL_CALL = "after_model_call"

MEMORY_LOOKUP_ACTION = "memory_lookup"
MESSAGE_MEMORY_LOOKUP_ACTION = "message_memory_lookup"

DEFAULT_MESSAGE_MEMORY_HOOK: dict[str, Any] = {
    "name": "message-memory-lookup",
    "description": (
        "Inject memories relevant to the user's latest message before the "
        "model is invoked."
    ),
    "trigger_event": BEFORE_MODEL_CALL,
    "action_type": MESSAGE_MEMORY_LOOKUP_ACTION,
    "content": "",
    "config": {
        "max_memories": 3,
        "include_archived": False,
    },
}

# Projects (2026-09-11): chats filed into a project inherit their project
# standing context through the system-prompt assembly in the engine path
# (lucent.llm.project_context — refreshed every turn from a fail-closed
# session-caller repo read threaded via session_state). No hook mediates it:
# hooks keep only the ranking-only memory boost below, and a legacy
# project-context hook definition (if one lingers) is deduped out as an
# unknown action type.

# Hook-UX (2026-09-10): message-lookup injection fetches FULL content for its
# selected results with one batched ``get_memories`` call and injects it until
# this byte budget is spent; remaining results keep the search-preview line.
MESSAGE_LOOKUP_FULL_CONTENT_BUDGET_BYTES = 6144

# Keep the first lookup compatible with the original message hook, then use
# shorter windows for the rest of a long request. Four-term follow-up windows
# work with the search endpoint's 67%-term match gate without requiring a
# memory to repeat every qualifier from a verbose user message.
MESSAGE_LOOKUP_PRIMARY_QUERY_TERMS = 8

INJECT_DECISIONS = frozenset({"inject", "allow", "replace_args"})


@dataclass(slots=True)
class HookExecution:
    """A hook output that should be injected into model-visible context."""

    hook_name: str
    text: str
    metadata: dict[str, Any]
    decision: str = "inject"
    replacement_arguments: dict[str, Any] | None = None
    replacement_result: str | None = None


@dataclass(slots=True)
class HookOutcome:
    """Aggregate result from one hook lifecycle phase.

    The class intentionally behaves like a sequence of ``HookExecution`` so
    older call sites/tests that treated hook output as a plain list continue to
    work while newer code can inspect blocking/rewrite decisions.
    """

    executions: list[HookExecution]
    block_message: str | None = None
    modified_arguments: dict[str, Any] | None = None
    modified_result: str | None = None

    def __iter__(self):
        return iter(self.executions)

    def __len__(self) -> int:
        return len(self.executions)

    def __getitem__(self, index: int) -> HookExecution:
        return self.executions[index]

    @property
    def blocked(self) -> bool:
        return self.block_message is not None

    @property
    def injectable_executions(self) -> list[HookExecution]:
        return [
            execution
            for execution in self.executions
            if execution.text and execution.decision in INJECT_DECISIONS
        ]


class HookManager:
    """Run approved hooks around LLM/model/tool lifecycle events.

    ``session_state`` is an optional per-conversation dict threaded through the
    engine so hook state survives across turns of one conversation (message
    pipeline design §5). The message-lookup hook keeps its injected-memory
    dedup set at ``session_state["injected_memory_ids"]``.
    """

    def __init__(
        self,
        hooks: list[dict[str, Any]] | None = None,
        session_state: dict[str, Any] | None = None,
    ):
        self.hooks = _dedupe_hooks([
            DEFAULT_FILE_MEMORY_HOOK,
            DEFAULT_MESSAGE_MEMORY_HOOK,
            *(hooks or []),
        ])
        self.session_state = session_state if session_state is not None else {}

    async def before_tool_call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        memory_bridge: Any | None,
    ) -> HookOutcome:
        """Run before-tool hooks and return context/decision output."""
        return await self._run_event_hooks(
            event=BEFORE_TOOL_CALL,
            tool_name=tool_name,
            arguments=arguments,
            memory_bridge=memory_bridge,
            session_state=self.session_state,
        )

    async def after_tool_call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        tool_result: str,
        memory_bridge: Any | None,
    ) -> HookOutcome:
        """Run after-tool hooks and return context/result rewrite decisions."""
        return await self._run_event_hooks(
            event=AFTER_TOOL_CALL,
            tool_name=tool_name,
            arguments=arguments,
            tool_result=tool_result,
            memory_bridge=memory_bridge,
        )

    async def before_model_call(
        self,
        *,
        messages: list[dict[str, Any]],
        memory_bridge: Any | None = None,
        current_user_text: str | None = None,
    ) -> HookOutcome:
        """Run hooks immediately before a model invocation.

        ``memory_bridge`` is optional: it is required only by memory-lookup
        hooks, which no-op when it is absent (message pipeline design §2 —
        model-phase lookups were previously unreachable because this method
        never passed a bridge or a tool name).

        ``current_user_text`` is the raw text of the user message that started
        this turn. The message-memory-lookup hook extracts its search terms
        from it in preference to the (possibly transcript-flattened) prompt
        inside ``messages``, which keeps the hook anchored to the current turn
        without depending on when a session-state side channel was last
        written.
        """
        return await self._run_event_hooks(
            event=BEFORE_MODEL_CALL,
            messages=messages,
            memory_bridge=memory_bridge,
            current_user_text=current_user_text,
        )

    async def after_model_call(
        self,
        *,
        messages: list[dict[str, Any]],
        model_text: str,
    ) -> HookOutcome:
        """Run hooks immediately after a model response."""
        return await self._run_event_hooks(
            event=AFTER_MODEL_CALL,
            messages=messages,
            model_text=model_text,
        )

    async def _run_event_hooks(
        self,
        *,
        event: str,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
        tool_result: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        model_text: str | None = None,
        memory_bridge: Any | None = None,
        current_user_text: str | None = None,
        session_state: dict[str, Any] | None = None,
    ) -> HookOutcome:
        """Run all hooks matching a lifecycle event."""
        outputs: list[HookExecution] = []
        current_arguments = dict(arguments or {})
        modified_result: str | None = None
        block_message: str | None = None
        for hook in self.hooks:
            if not _event_matches(str(hook.get("trigger_event") or ""), event):
                continue
            config = _merged_config(hook)
            if not _tool_matches(tool_name, config):
                continue
            try:
                if hook.get("action_type") == MEMORY_LOOKUP_ACTION:
                    if not tool_name:
                        continue
                    result = await _run_memory_lookup_hook(
                        hook=hook,
                        config=config,
                        tool_name=tool_name,
                        arguments=current_arguments,
                        memory_bridge=memory_bridge,
                        session_state=session_state,
                    )
                elif hook.get("action_type") == MESSAGE_MEMORY_LOOKUP_ACTION:
                    if event != BEFORE_MODEL_CALL or not messages:
                        continue
                    result = await _run_message_memory_lookup_hook(
                        hook=hook,
                        config=config,
                        messages=messages,
                        memory_bridge=memory_bridge,
                        session_state=self.session_state,
                        current_user_text=current_user_text,
                    )
                elif hook.get("action_type") == "static_context":
                    result = _run_static_context_hook(
                        hook=hook,
                        config=config,
                        tool_name=tool_name,
                        arguments=current_arguments,
                    )
                elif hook.get("action_type") == "command":
                    result = await _run_command_hook(
                        hook=hook,
                        config=config,
                        event=event,
                        tool_name=tool_name,
                        arguments=current_arguments,
                        tool_result=modified_result if modified_result is not None else tool_result,
                        messages=messages,
                        model_text=model_text,
                    )
                else:
                    continue
                if result:
                    outputs.append(result)
                    if result.decision == "block":
                        block_message = result.text or f"Blocked by hook {result.hook_name}."
                        break
                    if (
                        result.decision == "replace_args"
                        and result.replacement_arguments is not None
                    ):
                        current_arguments = result.replacement_arguments
                    if (
                        result.decision == "replace_result"
                        and result.replacement_result is not None
                    ):
                        modified_result = result.replacement_result
            except Exception as exc:
                # Hook failures must stay visible (hook-UX, 2026-09-10): a
                # vanished error is indistinguishable from a hook that never
                # ran, so surface the exception class in the hook block. The
                # warning log carries the traceback for diagnosis.
                logger.warning("Hook %s failed", hook.get("name"), exc_info=True)
                outputs.append(
                    HookExecution(
                        hook_name=str(hook.get("name") or "hook"),
                        text=f"hook error: {type(exc).__name__}",
                        metadata={"hook_error": type(exc).__name__},
                    )
                )
        return HookOutcome(
            executions=outputs,
            block_message=block_message,
            modified_arguments=(
                current_arguments if current_arguments != (arguments or {}) else None
            ),
            modified_result=modified_result,
        )


def append_hook_context(tool_result: str, executions: list[HookExecution] | HookOutcome) -> str:
    """Append hook context to a tool result for model-visible injection."""
    if not executions:
        return tool_result
    chunks = [tool_result or ""]
    chunks.append("\n---\nLucent hook context:")
    for execution in executions:
        chunks.append(f"\n[{execution.hook_name}]\n{execution.text}")
    return "\n".join(chunks).strip()


def extract_semantic_terms(text: str, *, cap: int | None = None) -> list[str]:
    """Extract deterministic retrieval terms from a user message.

    Message-phase pipeline design (``docs/design/living-memory-inject-pipeline.md``
    §3): lowercase, split on non-word characters, then drop tokens that carry no
    retrieval signal — stopwords (D1), sub-3-char fragments (D2), pure numbers
    (D3), and path/URL/code-shaped tokens (D4). The result keeps message order
    and is capped at ``memory.inject_max_terms`` terms.

    The extractor is deterministic, dependency-free, and pure — notably it does
    NOT call the search API; querying is the injection layer's job.
    """
    survivors: list[str] = []
    seen: set[str] = set()
    term_cap = _message_lookup_max_terms() if cap is None else cap
    for token in re.split(r"\W+", (text or "").lower()):
        if not token:
            continue
        if token in _SEMANTIC_STOPWORDS:  # D1
            continue
        if len(token) < 3:  # D2
            continue
        if token.isdigit():  # D3
            continue
        if any(ch in token for ch in "/\\.@#{}"):  # D4
            continue
        if token in seen:
            continue
        seen.add(token)
        survivors.append(token)
        if len(survivors) >= term_cap:
            break
    return survivors


def extract_file_references(tool_name: str | None, arguments: dict[str, Any] | None) -> list[str]:
    """Extract likely file/path references from a tool call.

    The extractor is intentionally conservative about triggering on arbitrary
    strings: either the tool name must look file-ish, or the argument key must
    be a path/file key. Values are normalized and deduplicated.
    """
    if not arguments:
        return []
    tool_is_fileish = any(hint in (tool_name or "").lower() for hint in FILE_TOOL_HINTS)
    refs: list[str] = []

    def visit(value: Any, key: str | None = None) -> None:
        normalized_key = (key or "").replace("-", "_").lower()
        key_is_fileish = (
            normalized_key in FILE_ARGUMENT_KEYS
            or "path" in normalized_key
            or "file" in normalized_key
        )
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                visit(child_value, str(child_key))
            return
        if isinstance(value, list):
            for child in value:
                visit(child, key)
            return
        if not isinstance(value, str):
            return
        if not (tool_is_fileish or key_is_fileish):
            return
        for candidate in _split_path_candidates(value):
            if _looks_like_file_reference(candidate):
                refs.append(candidate)

    visit(arguments)
    return _dedupe_strings(refs)[:MAX_FILE_REFERENCES]


# Message-phase pipeline stopword set (design §3.3, D1). Closed-class English
# function vocabulary only — deliberately NOT config, so the set stays
# reviewable in one diff and the degenerate-gate hazard (§3.5) is unreachable.
# Contraction fragments left by ``\W+`` splitting (``don't`` → ``don``, ``t``)
# are absorbed here; extend only when live measurement shows a concrete leak.
_SEMANTIC_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "when", "while",
    "of", "to", "in", "on", "for", "with", "at", "by", "from", "as",
    "is", "are", "was", "were", "be", "been", "being", "am", "do", "does", "did",
    "have", "has", "had", "will", "would", "can", "could", "should", "shall",
    "may", "might", "must",
    "it", "its", "this", "that", "these", "those",
    "i", "im", "ive", "id", "ill", "you", "your", "youre", "youll", "youve", "youd",
    "we", "our", "us", "well", "lets", "let",
    "they", "them", "their", "theirs", "he", "she", "his", "her", "me", "my", "mine",
    "what", "which", "who", "whom", "whose", "where", "why", "how",
    "not", "no", "yes", "so", "than", "too", "very", "just", "also",
    "about", "into", "over", "under", "again", "once", "here", "there",
    "all", "any", "both", "each", "few", "more", "most", "other", "some",
    "such", "only", "own", "same", "s", "t", "d", "ll", "ve", "re", "don", "now",
    "get", "got", "make", "made", "want", "wanted", "need", "needed",
    "know", "knew", "think", "thought", "like",
    "okay", "ok", "yeah", "hey", "hi", "hello", "thanks", "thank", "please",
    # Negated-auxiliary contraction stems left by \W+ splitting: "isn't" →
    # "isn" + "t", "doesn't" → "doesn" + "t", etc. Without these the negation
    # fragments pass the filter and pollute otherwise-filler queries.
    "ain", "isn", "aren", "wasn", "weren", "hasn", "haven", "didn", "doesn",
    "didn", "couldn", "shouldn", "wouldn", "won", "shant", "mustnt", "neednt",
})


def _message_lookup_organization_id() -> Any | None:
    """Best-effort organization id for message-lookup runtime settings.

    The hook runtime runs inside an active Lucent session; the ambient
    request/daemon context resolved by ``get_runtime_setting`` covers the
    common case. Returns None (global defaults) when no context is ambient.
    """
    try:
        return runtime_settings._current_organization_id()
    except Exception:
        return None


def _message_lookup_min_similarity() -> float:
    """Injection-layer similarity threshold (design §4.2, calibrated 0.30)."""
    try:
        return float(
            runtime_settings.message_inject_min_similarity(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 0.30


def _message_lookup_max_terms() -> int:
    """Maximum extracted terms per message (design §3.4)."""
    try:
        return int(
            runtime_settings.message_inject_max_terms(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 8


def _message_lookup_max_score_drop() -> float:
    """Largest allowed gap from a query window's highest score."""
    try:
        return float(
            runtime_settings.message_inject_max_score_drop(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 0.15


def _message_lookup_max_memories() -> int:
    """Maximum memories injected per message (design §4.3)."""
    try:
        return int(
            runtime_settings.message_inject_max_memories(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 3


def _message_lookup_max_queries() -> int:
    """Maximum bounded memory searches for one user message."""
    try:
        return int(
            runtime_settings.message_inject_max_queries(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 5


def _message_lookup_followup_query_terms() -> int:
    """Terms in each long-message follow-up search window."""
    try:
        return int(
            runtime_settings.message_inject_followup_query_terms(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 4


def _message_inject_decision_gate_enabled() -> bool:
    """Whether injected memories are screened by a decision-class model."""
    try:
        return runtime_settings.message_inject_decision_gate_enabled(
            organization_id=_message_lookup_organization_id(),
        )
    except Exception:
        return False


def _message_inject_decision_gate_model_id() -> str | None:
    """Explicit decision-model id for the injection gate (None = auto)."""
    try:
        return runtime_settings.message_inject_decision_gate_model_id(
            organization_id=_message_lookup_organization_id(),
        )
    except Exception:
        return None


def _message_inject_decision_gate_threshold() -> float:
    """Relevance probability an injected memory must reach to survive."""
    try:
        return float(
            runtime_settings.message_inject_decision_gate_threshold(
                organization_id=_message_lookup_organization_id(),
            )
        )
    except Exception:
        return 0.7


async def _message_inject_decision_model_id() -> str | None:
    """Resolve the decision-class model for the injection gate (None = skip).

    Uses the shared resolver (in-memory registry first, DB fallback) — this
    is the hot per-message path, so the lookup usually never touches the DB.
    """
    try:
        return await resolve_decision_model_id(
            explicit_model_id=_message_inject_decision_gate_model_id(),
            organization_id=_message_lookup_organization_id(),
            prefer_db=False,
        )
    except Exception as exc:
        logger.warning("Message injection decision model lookup failed: %s", exc)
        return None


def build_message_lookup_queries(terms: list[str]) -> list[str]:
    """Build bounded, coverage-oriented queries for proactive retrieval.

    The original hook submitted one query made from the first eight terms.
    That works well for concise requests but makes long requests both less
    recall-friendly (later topics disappear) and overly strict under the
    search endpoint's all-term match gate. Keep that first, broad lookup for
    continuity, then cover later terms in smaller windows. The entire plan is
    bounded by runtime settings and does not change the shared search API.
    """
    if not terms:
        return []
    max_queries = max(1, min(_message_lookup_max_queries(), 8))
    followup_width = max(2, min(_message_lookup_followup_query_terms(), 8))
    first_width = min(MESSAGE_LOOKUP_PRIMARY_QUERY_TERMS, len(terms))
    queries = [" ".join(terms[:first_width])]
    remainder = terms[first_width:]
    followup_slots = max_queries - 1
    if len(remainder) <= followup_slots * followup_width:
        starts = range(0, len(remainder), followup_width)
    elif followup_slots == 1:
        starts = [max(0, len(remainder) - followup_width)]
    else:
        # Spread follow-ups across a sprawling sentence instead of using the
        # entire budget on its opening terms.
        max_start = len(remainder) - followup_width
        starts = [
            round(index * max_start / (followup_slots - 1))
            for index in range(followup_slots)
        ]
    for start in starts:
        if len(queries) >= max_queries:
            break
        query_terms = remainder[start:start + followup_width]
        if query_terms:
            queries.append(" ".join(query_terms))
    return queries


def _message_lookup_sentence_spans(text: str) -> list[str]:
    """Return compact, ordered sentence-like spans from a user message."""
    spans: list[str] = []
    for paragraph in re.split(r"\n\s*\n+", text or ""):
        for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
            sentence = sentence.strip()
            if sentence and extract_semantic_terms(sentence, cap=1):
                spans.append(sentence)
    return spans


def _message_lookup_anchor_spans(text: str) -> list[str]:
    """Find small, high-signal phrases worth querying independently.

    This is intentionally lexical and conservative: quoted text, inline-code
    text, path-like identifiers, and multi-word capitalized names are useful
    anchors without introducing a model call or a separate NER dependency.
    """
    matches: list[str] = []
    patterns = (
        r"`([^`\n]{3,160})`",
        r"[\"“]([^\"”\n]{3,160})[\"”]",
        r"(?:[A-Za-z0-9_.-]+[/\\]){1,}[A-Za-z0-9_.-]+",
        r"\b[A-Z][A-Za-z0-9_-]+(?:\s+[A-Z][A-Za-z0-9_-]+){1,3}\b",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text or ""):
            value = match.group(1) if match.lastindex else match.group(0)
            terms = extract_semantic_terms(value, cap=8)
            if len(terms) >= 2:
                matches.append(" ".join(terms))
    return _dedupe_strings(matches)[:4]


def build_message_lookup_plan(text: str) -> list[dict[str, str]]:
    """Build a fixed-cost retrieval plan that covers a long message.

    A user usually puts the actionable request near the end, so the final
    meaningful sentence leads. The plan then reserves budget for explicit
    anchors and samples the middle and beginning of the message. A long
    sentence is split into the same broad-plus-follow-up windows used by the
    prior implementation. This keeps the search API unchanged while avoiding
    the old "first N terms decide everything" failure mode.
    """
    max_queries = max(1, min(_message_lookup_max_queries(), 8))
    sentence_spans = _message_lookup_sentence_spans(text)
    if not sentence_spans:
        return []

    selected: list[tuple[str, str]] = [("latest_request", sentence_spans[-1])]
    selected.extend(("anchor", anchor) for anchor in _message_lookup_anchor_spans(text))
    for index, label in ((len(sentence_spans) // 2, "middle"), (0, "opening")):
        span = sentence_spans[index]
        if span != sentence_spans[-1]:
            selected.append((label, span))

    chunk_sets = [
        (source, build_message_lookup_queries(extract_semantic_terms(span)))
        for source, span in selected
    ]
    plan: list[dict[str, str]] = []
    seen_queries: set[str] = set()
    # Use every span's primary query before returning to its follow-up chunks.
    # A sprawling final sentence must not starve anchors or surrounding context.
    max_chunks = max((len(queries) for _source, queries in chunk_sets), default=0)
    for chunk_index in range(max_chunks):
        for source, queries in chunk_sets:
            if chunk_index >= len(queries):
                continue
            query = queries[chunk_index]
            if query in seen_queries:
                continue
            seen_queries.add(query)
            plan.append({"source": source, "query": query})
            if len(plan) >= max_queries:
                return plan
    return plan


async def _search_message_memory_candidates(
    memory_bridge: Any,
    *,
    queries: list[str],
    limit: int,
    include_archived: bool,
) -> list[dict[str, Any]]:
    """Search bounded query windows and merge candidates by best score.

    Searches are concurrent to keep a long-message lookup near the latency of
    one search. Results retain server order for ties, while a memory returned
    by more than one window keeps its best similarity score.
    """
    payloads = [
        {
            "query": query,
            "limit": limit,
            "include_archived": include_archived,
        }
        for query in queries
    ]
    results = await asyncio.gather(*[
        memory_bridge.call_tool("search_memories_full", payload)
        for payload in payloads
    ])
    merged: dict[str, tuple[dict[str, Any], float, float, int]] = {}
    for result_index, raw in enumerate(results):
        ranked = _parse_memory_search_result(raw)
        scored: list[tuple[dict[str, Any], float]] = []
        for memory in ranked:
            try:
                score = float(memory.get("similarity_score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            scored.append((memory, score))
        best_score = max((score for _memory, score in scored), default=0.0)
        for memory_index, (memory, score) in enumerate(scored):
            memory_id = str(memory.get("id") or "")
            if not memory_id:
                continue
            order = result_index * limit + memory_index
            score_drop = max(0.0, best_score - score)
            existing = merged.get(memory_id)
            if existing is None:
                candidate = dict(memory)
                candidate["_injection_min_query_score_drop"] = score_drop
                merged[memory_id] = (candidate, score, score_drop, order)
            elif score > existing[1]:
                candidate = dict(memory)
                candidate["_injection_min_query_score_drop"] = min(existing[2], score_drop)
                merged[memory_id] = (candidate, score, min(existing[2], score_drop), order)
            elif score_drop < existing[2]:
                existing[0]["_injection_min_query_score_drop"] = score_drop
                merged[memory_id] = (existing[0], existing[1], score_drop, existing[3])
    return [
        item[0]
        for item in sorted(
            merged.values(),
            key=lambda item: (-item[1], item[3]),
        )
    ]


def _is_first_model_call_after_user_message(
    messages: list[dict[str, Any]] | None,
) -> bool:
    """True when no assistant/tool messages follow the last human message.

    Round-1 turn guard (design §5.3 rule 1): ``before_model_call`` fires once
    per tool-loop round, so this distinguishes the first model call that sees a
    user's message from later rounds of the same turn — injection happens once
    per user message.
    """
    last_user_index = None
    for index, message in enumerate(messages or []):
        if message.get("role") == "user":
            last_user_index = index
    if last_user_index is None:
        return False
    return not any(
        message.get("role") in ("assistant", "tool")
        for message in (messages or [])[last_user_index + 1:]
    )


def _project_memory_ids_from_session_state(
    session_state: dict[str, Any] | None,
) -> set[str]:
    """Extract the chat's project-attached memory ids (fail-closed, ranking-only).

    The id set is loaded by the session caller (chat.py, via
    ``ProjectRepository.get_context_for_session``, which returns ids — never
    content — for memories attached to the chat's project) and threaded
    through ``session_state["_project_context"]["memory_ids"]``. Hooks never
    touch the DB; an absent or malformed key means plain "no boost". The set
    only reorders candidates the scoped search already returned — it never
    injects anything that was not returned, so it cannot widen what the
    model sees.
    """
    if not session_state:
        return set()
    context = session_state.get("_project_context")
    if not isinstance(context, dict):
        return set()
    raw_ids = context.get("memory_ids")
    if not isinstance(raw_ids, (list, tuple, set)):
        return set()
    return {str(m) for m in raw_ids if m}


async def _run_memory_lookup_hook(
    *,
    hook: dict[str, Any],
    config: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
    memory_bridge: Any | None,
    session_state: dict[str, Any] | None = None,
) -> HookExecution | None:
    if memory_bridge is None:
        return None
    file_refs = extract_file_references(tool_name, arguments)
    if not file_refs:
        return None

    max_memories = int(config.get("max_memories") or 3)
    max_memories = max(1, min(max_memories, 10))
    memory_type = config.get("memory_type") or "technical"
    include_archived = bool(config.get("include_archived", False))

    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in file_refs[:3]:
        queries = _queries_for_file_ref(ref)
        for query in queries:
            if len(found) >= max_memories:
                break
            payload = {
                "query": query,
                "type": memory_type,
                "limit": max_memories,
                "include_archived": include_archived,
            }
            raw = await memory_bridge.call_tool("search_memories_full", payload)
            for memory in _parse_memory_search_result(raw):
                memory_id = str(memory.get("id"))
                if memory_id in seen:
                    continue
                seen.add(memory_id)
                found.append(memory)
                if len(found) >= max_memories:
                    break
        if len(found) >= max_memories:
            break

    if not found:
        return None

    lines = [
        "Relevant accessible memories for files referenced by this tool call:",
        *(f"- `{ref}`" for ref in file_refs[:3]),
        "",
    ]
    for memory in found:
        tags = ", ".join((memory.get("tags") or [])[:5])
        content = _single_line(str(memory.get("content") or ""))[:500]
        # Full 36-char UUID, never a prefix: the id in the injected text is
        # the only memory handle a model can pass back to get_memory, and an
        # 8-char prefix taught models to invent the missing suffix.
        mid = str(memory.get("id", ""))
        prefix = f"- {mid}"
        if tags:
            prefix += f" [{tags}]"
        lines.append(f"{prefix}: {content}")

    return HookExecution(
        hook_name=str(hook.get("name") or "memory_lookup"),
        text="\n".join(lines),
        metadata={
            "file_refs": file_refs,
            "memory_count": len(found),
            "memories": [
                {
                    "id": str(memory.get("id", "")),
                    "tags": list((memory.get("tags") or [])[:5]),
                    "content": _single_line(str(memory.get("content") or ""))[:500],
                }
                for memory in found
            ],
        },
    )


async def _run_message_memory_lookup_hook(
    *,
    hook: dict[str, Any],
    config: dict[str, Any],
    messages: list[dict[str, Any]],
    memory_bridge: Any | None,
    session_state: dict[str, Any] | None,
    current_user_text: str | None = None,
) -> HookExecution | None:
    """Message-phase injection layer (living-memory pipeline, design §2–§5).

    Takes the latest user message, extracts deterministic terms, searches the
    memory API, filters results client-side on ``similarity_score``, and
    injects up to ``max_memories`` memories with FULL content (one batched
    ``get_memories`` call, ~6KB byte budget; search-preview lines for
    anything past the budget). The score-spread cut and cross-turn dedup set
    apply only when the decision-model gate is off; with the gate on it
    screens every similarity-qualified candidate and is the relevance
    authority. Pre-search failure
    modes (no bridge, no terms, later rounds) no-op silently; once the search
    has run, a no-injection turn emits an explicit ``memory-lookup: 0
    injected`` silence line so it is distinguishable from a didn't-run turn.

    Extraction source priority (turn-anchoring, 2026-09-11): the caller-supplied
    ``current_user_text`` — the raw text of the message that started THIS turn
    — always wins, so the hook cannot depend on when a session-state side
    channel was last written. ``session_state["_latest_user_text"]`` is the
    legacy channel (chat.py pre-2026-09-11) and is still honored; the
    message-phase extraction source (first message of a fresh conversation and
    non-chat callers) is the final fallback.
    """
    if memory_bridge is None:
        return None
    # Round-1 turn guard (design §5.3 rule 1): inject only on the first model
    # call after the user's message, never on later tool-loop rounds.
    if not _is_first_model_call_after_user_message(messages):
        return None
    latest_user = next(
        (message for message in reversed(messages) if message.get("role") == "user"),
        None,
    )
    if latest_user is None:
        return None
    # Extraction source priority:
    #   1. ``current_user_text`` — explicit per-turn input from the engine
    #      (chat.py threads the current message every turn). Never stale by
    #      construction, because the engine passes it alongside the very
    #      messages the hook is guarding.
    #   2. ``session_state["_latest_user_text"]`` — legacy side channel
    #      (living-memory M3), kept for callers that thread it directly.
    #   3. The message-phase extraction source — first message of a fresh
    #      conversation and non-chat callers.
    threaded_text = session_state.get("_latest_user_text") if session_state else None
    explicit_text = (current_user_text or "").strip()
    threaded = str(threaded_text).strip() if threaded_text else ""
    if explicit_text:
        source_text = explicit_text
    elif threaded:
        source_text = threaded
    else:
        source_text = str(latest_user.get("content") or "")
    terms = extract_semantic_terms(source_text)
    if not terms:
        # Zero-term short-circuit (design §3.4): all-stopword/fragment messages
        # must never reach the search API — the SQL match gate degenerates to
        # match-all when every token is a stopword (§3.5).
        return None

    query_plan = build_message_lookup_plan(source_text)
    queries = [entry["query"] for entry in query_plan]
    limit = max(10, _message_lookup_max_memories() * 3)
    include_archived = bool(config.get("include_archived", False))
    candidates = await _search_message_memory_candidates(
        memory_bridge,
        queries=queries,
        limit=limit,
        include_archived=include_archived,
    )
    # Project-attached memory boost (Projects round 2): when the chat is
    # filed into a project, memories attached to that project rank first
    # among the candidates the search already returned. The search itself is
    # untouched (same query, same limit, same threshold/dedup/budget rules
    # below) — only the order in which qualifying candidates fill the cap
    # changes, and the server's own ranking order is preserved inside each
    # group (stable sort on the original index). The id set is loaded
    # fail-closed by the session caller (chat.py) and threaded via
    # session_state; hooks never touch the DB, and an absent/malformed key
    # means plain "no boost".
    project_memory_ids = _project_memory_ids_from_session_state(session_state)
    if project_memory_ids:
        order = list(range(len(candidates)))
        candidates = [
            memory
            for _, memory in sorted(
                zip(order, candidates),
                key=lambda pair: (
                    0 if str(pair[1].get("id") or "") in project_memory_ids else 1,
                    pair[0],
                ),
            )
        ]
    min_similarity = _message_lookup_min_similarity()

    # Decision-model relevance gate (memory.inject_decision_gate_*): set up
    # BEFORE any behavior changes, so an unresolved model cleanly disables
    # the gate and the flag-off path stays byte-for-byte. When the gate is
    # on, the filter loop must collect ALL survivors instead of breaking at
    # the cap — gating the already-capped set could only confirm what the
    # similarity threshold picked and could never sharpen anything.
    decision_gate: tuple[str, float] | None = None
    if _message_inject_decision_gate_enabled():
        gate_model = await _message_inject_decision_model_id()
        if gate_model is None:
            logger.warning(
                "Message memory injection gate enabled but no decision-class "
                "model resolved; gate skipped"
            )
        else:
            decision_gate = (gate_model, _message_inject_decision_gate_threshold())

    if not candidates:
        # Search ran and returned nothing injectable: emit the explicit
        # silence line (hook-UX) so this turn is distinguishable from a
        # turn where the hook did not run at all. The reason counters are
        # present even though they must be zero here — one line format means a
        # reader never has to guess which fields a given shape omits.
        return HookExecution(
            hook_name=str(hook.get("name") or "message_memory_lookup"),
            text=(
                "memory-lookup: 0 injected (0 deduped, 0 below threshold, "
                "0 outside score spread)"
            ),
            metadata={
                "terms": terms,
                "query": queries[0],
                "queries": queries,
                "query_plan": query_plan,
                "min_similarity": min_similarity,
                "memory_count": 0,
                "deduped": 0,
                "below_threshold": 0,
                "skipped": 0,
            },
        )

    max_memories = max(1, min(int(config.get("max_memories") or _message_lookup_max_memories()), 10))
    dedup_state = session_state if session_state is not None else {}
    injected_memory_ids: set[str] = dedup_state.setdefault(
        "injected_memory_ids",
        set(),
    )

    # Client-side threshold filter (design §4.3): the absolute similarity
    # floor always applies. The two recall-suppressing heuristics after it —
    # the per-window score-spread cut and the cross-turn dedup set — are
    # gate-off rules only:
    #
    #   * When the decision-model gate is active it is the relevance
    #     authority. A candidate dropped by the score-spread rule never
    #     reaches the gate, so a relevant memory can be lost because an
    #     unrelated top hit anchored the window (live case: a memory scoring
    #     0.55 against a 0.78 top hit was cut before the model ever saw it).
    #   * Hook context is transient — it is appended to one model invocation
    #     and never persisted in llm_messages — so "injected on a previous
    #     turn" does not mean the model still has it. Suppressing the memory
    #     as deduped makes the model permanently forget it for the rest of
    #     the conversation. With the gate on, the memory is re-evaluated
    #     against the current turn and re-injected only if still relevant.
    #
    # Skips are counted by reason so a no-injection turn can state why
    # (hook-UX silence line) instead of looking identical to a didn't-run turn.
    below_threshold = 0
    below_score_spread = 0
    deduped = 0
    injected: list[tuple[dict[str, Any], float]] = []
    max_score_drop = max(0.0, min(_message_lookup_max_score_drop(), 1.0))
    gate_active = decision_gate is not None
    collect_all = gate_active
    for memory in candidates:
        try:
            score = float(memory.get("similarity_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if score < min_similarity:
            below_threshold += 1
            continue
        try:
            score_drop = float(memory.get("_injection_min_query_score_drop") or 0.0)
        except (TypeError, ValueError):
            score_drop = 0.0
        if not gate_active and score_drop > max_score_drop:
            below_score_spread += 1
            continue
        memory_id = str(memory.get("id") or "")
        if not gate_active and memory_id and memory_id in injected_memory_ids:
            deduped += 1
            continue
        injected.append((memory, score))
        if not collect_all and len(injected) >= max_memories:
            break

    # Decision-model relevance screen: one System One call per message, one
    # ``noul`` question per surviving candidate. The gate NEVER raises out
    # of the hook (HookManager renders escaping hook exceptions as a visible
    # "hook error:" chip) and fail-open means the gate can only ever REMOVE
    # candidates — a failed screen leaves the pre-gate survivor set intact.
    gate_ran = decision_gate is not None
    decision_gated = 0
    decision_overflow = 0
    decision_scores: dict[str, float] = {}
    decision_model_id: str | None = None
    decision_gate_failure: str | None = None
    decision_gate_duration_ms: int = 0
    decision_gate_input_tokens: int = 0
    decision_gate_output_tokens: int = 0
    if decision_gate is not None:
        decision_model_id, gate_threshold = decision_gate
        try:
            gated_window = injected[:MEMORY_INJECT_DECISION_MAX_QUESTIONS]
            decision_overflow = len(injected) - len(gated_window)
            state_fields, gated = build_gate_state(
                user_text=source_text,
                messages=messages,
                session_state=session_state,
                candidates=gated_window,
            )
            outcome = await run_injection_gate(
                decision_model_id,
                state_fields,
                gated,
                threshold=gate_threshold,
            )
            decision_scores = {
                str(memory.get("id") or ""): round(
                    outcome.scores.get(field, 0.0), 4
                )
                for field, memory in gated
            }
            decision_gate_duration_ms = outcome.duration_ms
            decision_gate_input_tokens = outcome.input_tokens
            decision_gate_output_tokens = outcome.output_tokens
            if outcome.verdict == "skipped":
                # Whole screen unusable: fail open; nothing was screened away.
                decision_gate_failure = outcome.error
                decision_overflow = 0
            else:
                # The gate is the relevance authority, so survivors are
                # ordered by its score before the inject_max_memories cap:
                # a lower-similarity memory the model judged most relevant
                # must not lose a slot to a higher-similarity neighbour.
                ranked_kept = sorted(
                    (
                        (outcome.scores.get(field, 0.0), memory, score)
                        for (memory, score), (field, _memory) in zip(gated_window, gated)
                        if field in outcome.kept_fields
                    ),
                    key=lambda item: item[0],
                    reverse=True,
                )
                kept = [(memory, score) for _gate_score, memory, score in ranked_kept]
                decision_gated = len(gated_window) - len(kept)
                injected = kept
        except Exception as exc:
            logger.warning(
                "Message memory injection gate failed; proceeding unfiltered",
                exc_info=True,
            )
            decision_gate_failure = str(exc)
            decision_overflow = 0
    injected = injected[:max_memories]
    if not injected:
        # Every reason must appear here. ``below_score_spread`` used to be
        # omitted, so a turn where candidates were cut for relevance spread read
        # exactly like a turn where nothing matched — the caller could not tell a
        # deliberate precision cut from an empty corpus.
        if gate_ran and decision_gated > 0 and not decision_gate_failure:
            silence_text = (
                "memory-lookup: 0 injected "
                f"({decision_gated} gated, {decision_overflow} overflow, "
                f"{deduped} deduped, {below_threshold} below threshold, "
                f"{below_score_spread} outside score spread)"
            )
        else:
            silence_text = (
                "memory-lookup: 0 injected "
                f"({deduped} deduped, {below_threshold} below threshold, "
                f"{below_score_spread} outside score spread)"
            )
        metadata = {
            "terms": terms,
            "query": queries[0],
            "queries": queries,
            "query_plan": query_plan,
            "min_similarity": min_similarity,
            "memory_count": 0,
            "deduped": deduped,
            "below_threshold": below_threshold,
            "below_score_spread": below_score_spread,
            "max_score_drop": max_score_drop,
            "skipped": (
                deduped + below_threshold + below_score_spread
                + decision_gated + decision_overflow
            ),
        }
        if gate_ran:
            metadata.update({
                "decision_gate": True,
                "decision_model": decision_model_id,
                "decision_gated": decision_gated,
                "decision_overflow": decision_overflow,
                "decision_scores": decision_scores,
                # The gate runs inline, before the model answers. Without this
                # a slow screen is invisible until it crosses the timeout and
                # turns into a silent fail-open.
                "decision_gate_duration_ms": decision_gate_duration_ms,
                "decision_input_tokens": decision_gate_input_tokens,
                "decision_output_tokens": decision_gate_output_tokens,
            })
            if decision_gate_failure:
                metadata["decision_skipped"] = decision_gate_failure
        return HookExecution(
            hook_name=str(hook.get("name") or "message_memory_lookup"),
            text=silence_text,
            metadata=metadata,
        )
    injected_memory_ids.update(str(memory.get("id") or "") for memory, _ in injected)

    # Full-content injection (hook-UX, 2026-09-10): search results are
    # truncated ~1000-char previews, which forced a truncate-then-get_memory
    # round-trip in the model. Fetch full content for the selected ids with
    # ONE batched ``get_memories`` call and inject it until the byte budget
    # is spent; results beyond the budget keep their search-preview line.
    # The search API itself is untouched (settled M2 decision: injection
    # layer only).
    full_contents = await _fetch_full_contents(memory_bridge, injected)

    lines = [
        "Relevant accessible memories for the user's message:",
        "",
    ]
    used_bytes = 0
    full_ids: set[str] = set()
    for memory, _score in injected:
        tags = ", ".join((memory.get("tags") or [])[:5])
        # Full 36-char UUID, never a prefix: the id in the injected text is
        # the only memory handle a model can pass back to get_memory, and an
        # 8-char prefix taught models to invent the missing suffix.
        mid = str(memory.get("id", ""))
        prefix = f"- {mid}"
        if tags:
            prefix += f" [{tags}]"
        memory_id = str(memory.get("id") or "")
        full = full_contents.get(memory_id)
        if full is not None:
            encoded = full.encode("utf-8")
            if used_bytes + len(encoded) <= MESSAGE_LOOKUP_FULL_CONTENT_BUDGET_BYTES:
                used_bytes += len(encoded)
                full_ids.add(memory_id)
                lines.append(f"{prefix}: {full}")
                continue
            # Over budget (or oversized on its own): preview line instead.
        content = _single_line(str(memory.get("content") or ""))[:500]
        lines.append(f"{prefix}: {content}")

    metadata = {
        "terms": terms,
        "query": queries[0],
        "queries": queries,
        "query_plan": query_plan,
        "min_similarity": min_similarity,
        "memory_count": len(injected),
        "deduped": deduped,
        "below_threshold": below_threshold,
        "below_score_spread": below_score_spread,
        "max_score_drop": max_score_drop,
        "skipped": (
            deduped + below_threshold + below_score_spread
            + decision_gated + decision_overflow
        ),
        "full_content_count": len(full_ids),
        "full_content_bytes": used_bytes,
        "memory_ids": [str(memory.get("id", "")) for memory, _ in injected],
        "scores": [round(score, 3) for _, score in injected],
        "memories": [
            {
                "id": str(memory.get("id", "")),
                "tags": list((memory.get("tags") or [])[:5]),
                "content": _single_line(str(memory.get("content") or ""))[:500],
                "full": str(memory.get("id") or "") in full_ids,
            }
            for memory, _ in injected
        ],
    }
    if gate_ran:
        metadata.update({
            "decision_gate": True,
            "decision_model": decision_model_id,
            "decision_gated": decision_gated,
            "decision_overflow": decision_overflow,
            "decision_scores": decision_scores,
            "decision_gate_duration_ms": decision_gate_duration_ms,
            "decision_input_tokens": decision_gate_input_tokens,
            "decision_output_tokens": decision_gate_output_tokens,
        })
        if decision_gate_failure:
            metadata["decision_skipped"] = decision_gate_failure
    return HookExecution(
        hook_name=str(hook.get("name") or "message_memory_lookup"),
        text="\n".join(lines),
        metadata=metadata,
    )


async def _fetch_full_contents(
    memory_bridge: Any,
    injected: list[tuple[dict[str, Any], float]],
) -> dict[str, str]:
    """Fetch full content for injected memories in one batched call.

    Uses ``get_memories`` (single call, all ids) so the injection layer adds
    exactly one extra memory-server round-trip per turn. Returns
    ``{memory_id: full_content}``; any failure degrades to an empty mapping,
    which makes every result fall back to its search preview.
    """
    memory_ids = [
        memory_id
        for memory_id in (str(memory.get("id") or "") for memory, _score in injected)
        if memory_id
    ]
    if not memory_ids:
        return {}
    try:
        raw = await memory_bridge.call_tool("get_memories", {"memory_ids": memory_ids})
    except Exception as exc:
        logger.warning("Full-content fetch failed for message-lookup: %s", exc)
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("error"):
        return {}
    fetched = data.get("memories")
    if not isinstance(fetched, list):
        return {}
    contents: dict[str, str] = {}
    for memory in fetched:
        if not isinstance(memory, dict):
            continue
        memory_id = str(memory.get("id") or "")
        content = memory.get("content")
        if memory_id and content:
            contents[memory_id] = str(content)
    return contents


def _run_static_context_hook(
    *,
    hook: dict[str, Any],
    config: dict[str, Any],
    tool_name: str | None,
    arguments: dict[str, Any],
) -> HookExecution | None:
    file_refs = extract_file_references(tool_name, arguments)
    if config.get("require_file_reference", False) and not file_refs:
        return None
    content = str(hook.get("content") or config.get("content") or "").strip()
    if not content:
        return None
    return HookExecution(
        hook_name=str(hook.get("name") or "static_context"),
        text=content,
        metadata={"file_refs": file_refs},
    )


async def _run_command_hook(
    *,
    hook: dict[str, Any],
    config: dict[str, Any],
    event: str,
    tool_name: str | None,
    arguments: dict[str, Any],
    tool_result: str | None = None,
    messages: list[dict[str, Any]] | None = None,
    model_text: str | None = None,
) -> HookExecution | None:
    """Run an approved command hook and inject bounded stdout/stderr.

    Command hooks may provide either:
    - ``config.command`` as a shell string or argv list, or
    - hook ``content`` as a shell script body.

    The hook event is provided on stdin as JSON by default. The same values are
    also exposed through LUCENT_HOOK_* environment variables for shell scripts.
    """
    file_refs = extract_file_references(tool_name, arguments)
    if config.get("require_file_reference", False) and not file_refs:
        return None

    command = config.get("command")
    script = str(hook.get("content") or "").strip()
    if not command and not script:
        return None

    timeout_seconds = _clamped_int(config.get("timeout_seconds"), default=10, minimum=1, maximum=60)
    max_output_chars = _clamped_int(
        config.get("max_output_chars"), default=4000, minimum=500, maximum=20000,
    )
    include_stderr = bool(config.get("include_stderr", True))

    payload = {
        "event": event,
        "hook_name": str(hook.get("name") or "command"),
        "tool_name": tool_name,
        "arguments": arguments,
        "tool_result": tool_result,
        "messages": messages or [],
        "model_text": model_text,
        "file_refs": file_refs,
    }
    stdin_bytes = None
    if config.get("pass_input", True):
        stdin_bytes = (json.dumps(payload, default=str) + "\n").encode()

    env = os.environ.copy()
    env.update({
        "LUCENT_HOOK_NAME": payload["hook_name"],
        "LUCENT_HOOK_EVENT": payload["event"],
        "LUCENT_TOOL_NAME": tool_name or "",
        "LUCENT_FILE_REFS": json.dumps(file_refs),
    })
    extra_env = config.get("env")
    if isinstance(extra_env, dict):
        env.update({str(k): str(v) for k, v in extra_env.items()})

    cwd = config.get("cwd") if isinstance(config.get("cwd"), str) else None
    stdin_pipe = asyncio.subprocess.PIPE if stdin_bytes is not None else None
    try:
        if isinstance(command, list):
            argv = [str(part) for part in command if str(part)]
            if not argv:
                return None
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=stdin_pipe,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )
        else:
            shell_command = str(command or script).strip()
            if not shell_command:
                return None
            proc = await asyncio.create_subprocess_shell(
                shell_command,
                stdin=stdin_pipe,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )
        stdout, stderr = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout_seconds)
        timed_out = False
    except TimeoutError:
        proc.kill()
        stdout, stderr = await proc.communicate()
        timed_out = True

    stdout_text = stdout.decode(errors="replace").strip()
    stderr_text = stderr.decode(errors="replace").strip()
    text_parts: list[str] = []
    if timed_out:
        text_parts.append(f"Command timed out after {timeout_seconds} seconds.")
    elif proc.returncode:
        text_parts.append(f"Command exited with code {proc.returncode}.")
    if stdout_text:
        text_parts.append(stdout_text)
    if stderr_text and (include_stderr or timed_out or proc.returncode):
        text_parts.append("STDERR:\n" + stderr_text)

    text = "\n".join(text_parts).strip()
    if not text:
        return None
    if len(text) > max_output_chars:
        text = text[:max_output_chars].rstrip() + "\n… output truncated …"

    decision, parsed_text, replacement_arguments, replacement_result, extra_metadata = (
        _parse_command_output(text)
    )
    if len(parsed_text) > max_output_chars:
        parsed_text = parsed_text[:max_output_chars].rstrip() + "\n… output truncated …"

    return HookExecution(
        hook_name=payload["hook_name"],
        text=parsed_text,
        metadata={
            "file_refs": file_refs,
            "return_code": proc.returncode,
            "timed_out": timed_out,
            **extra_metadata,
        },
        decision=decision,
        replacement_arguments=replacement_arguments,
        replacement_result=replacement_result,
    )


def _event_matches(trigger_event: str, event: str) -> bool:
    if trigger_event == event:
        return True
    return trigger_event == LEGACY_TOOL_CALL_EVENT and event == BEFORE_TOOL_CALL


def _tool_matches(tool_name: str | None, config: dict[str, Any]) -> bool:
    if tool_name is None:
        return True
    tool_names = config.get("tool_names") or ["*"]
    if isinstance(tool_names, str):
        tool_names = [tool_names]
    normalized = {str(name) for name in tool_names}
    return "*" in normalized or tool_name in normalized


def _parse_command_output(
    text: str,
) -> tuple[str, str, dict[str, Any] | None, str | None, dict[str, Any]]:
    """Parse command-hook stdout as optional JSON decision protocol.

    Plain text remains an ``inject`` decision. JSON output can request:
    - ``{"action": "block", "message": "..."}``
    - ``{"action": "replace_args", "arguments": {...}}``
    - ``{"action": "replace_result", "result": "..."}``
    - ``{"action": "inject", "context": "..."}``
    - ``{"action": "allow"}``
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return "inject", text, None, None, {}
    if not isinstance(data, dict):
        return "inject", text, None, None, {}

    decision = str(data.get("action") or data.get("decision") or "inject")
    if decision in {"continue", "pass"}:
        decision = "allow"
    if decision not in {"allow", "inject", "block", "replace_args", "replace_result"}:
        decision = "inject"

    output_text = str(
        data.get("context")
        or data.get("message")
        or data.get("text")
        or data.get("output")
        or ""
    ).strip()
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}

    replacement_arguments = None
    if decision == "replace_args":
        candidate = None
        for key in ("arguments", "tool_args", "replacement_arguments"):
            if key in data:
                candidate = data[key]
                break
        if isinstance(candidate, dict):
            replacement_arguments = candidate
        else:
            decision = "inject"

    replacement_result = None
    if decision == "replace_result":
        candidate = None
        for key in ("result", "tool_result", "replacement_result"):
            if key in data:
                candidate = data[key]
                break
        if candidate is not None:
            replacement_result = str(candidate)
            if not output_text:
                output_text = replacement_result
        else:
            decision = "inject"

    if decision == "block" and not output_text:
        output_text = "Blocked by hook."

    return decision, output_text, replacement_arguments, replacement_result, metadata


def _clamped_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _merged_config(hook: dict[str, Any]) -> dict[str, Any]:
    config = _ensure_dict(hook.get("config"))
    override = _ensure_dict(hook.get("config_override"))
    return {**config, **override}


def _ensure_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _dedupe_hooks(hooks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for hook in hooks:
        name = str(hook.get("name") or hook.get("id") or "")
        if not name or name in seen:
            continue
        if hook.get("status") not in (None, "active"):
            continue
        seen.add(name)
        out.append(hook)
    return out


def _dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        cleaned = value.strip().strip('"\'`')
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def _split_path_candidates(value: str) -> list[str]:
    if "\n" in value:
        parts = re.split(r"[\s,]+", value)
        return [p for p in parts if p]
    return [value.strip()]


def _looks_like_file_reference(value: str) -> bool:
    if not value or len(value) > 500:
        return False
    lower = value.lower()
    if lower.startswith(("http://", "https://")):
        return False
    if lower.startswith("file://"):
        return True
    if "/" in value or "\\" in value:
        return True
    return bool(re.search(r"\.[a-z0-9]{1,12}$", value, flags=re.IGNORECASE))


def _queries_for_file_ref(ref: str) -> list[str]:
    cleaned = ref.removeprefix("file://")
    path = PurePosixPath(cleaned.replace("\\", "/"))
    queries = [cleaned]
    if path.name and path.name != cleaned:
        queries.append(path.name)
    parent = str(path.parent)
    if parent and parent not in (".", "/"):
        queries.append(parent)
    return _dedupe_strings(queries)


def _parse_memory_search_result(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("error"):
        return []
    memories = data.get("memories") or []
    return [m for m in memories if isinstance(m, dict)]


def _single_line(value: str) -> str:
    return " ".join(value.split())
