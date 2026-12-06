"""Request review lifecycle extracted from the daemon orchestrator.

Functions accept the live daemon instance and read shared state through the
runtime module, avoiding stale configuration snapshots and circular imports.
"""

from __future__ import annotations

from lucent.db.daemon import DaemonRepository
from daemon.review.decision_gate import (
    DecisionGateOutcome,
    _auto_resolve_review_task,
    maybe_decision_gate,
    pass_note,
    pre_screen_text,
)
from daemon.runtime.module_proxy import runtime


class RequestReviewMixin:
    """Request-level review behavior composed into the daemon runtime."""

    def _is_request_review_task(self, task: dict):
        return _is_request_review_task(self, task)

    def _parse_review_decision(self, text: str):
        return _parse_review_decision(self, text)

    async def _find_review_agent_type(self, org_id: str, requesting_user_id: str):
        return await _find_review_agent_type(self, org_id, requesting_user_id)

    async def _resolve_review_requesting_user_id(
        self, *, org_id: str, requester_user_id: str
    ):
        return await _resolve_review_requesting_user_id(
            self, org_id=org_id, requester_user_id=requester_user_id
        )

    async def _create_request_review_task(self, request_id: str, request_data: dict):
        return await _create_request_review_task(self, request_id, request_data)

    async def _maybe_decision_gate(
        self, request_id: str, request_data: dict
    ) -> DecisionGateOutcome:
        return await maybe_decision_gate(self, request_id, request_data)

    async def _auto_resolve_review_task(
        self, review_task: dict, request_id: str, outcome: DecisionGateOutcome
    ) -> bool:
        return await _auto_resolve_review_task(self, review_task, request_id, outcome)

    async def _ensure_request_review_tasks(self):
        return await _ensure_request_review_tasks(self)

    async def _process_request_review_task(self, task: dict, review_result: str):
        return await _process_request_review_task(self, task, review_result)

    async def _handle_review_task_failure(
        self, task: dict, reason: str, review_result: str | None = None
    ):
        return await _handle_review_task_failure(self, task, reason, review_result)

    async def _repair_structured_output(
        self,
        task_id: str,
        original_result: str,
        output_contract: dict | None,
        model: str,
        organization_id: str,
        user_id: str,
    ):
        return await _repair_structured_output(
            self,
            task_id,
            original_result,
            output_contract,
            model,
            organization_id,
            user_id,
        )


def _is_request_review_task(daemon, task: dict) -> bool:
    """Identify daemon-created post-completion review tasks.

        Matches the canonical review-task title only. The legacy substring
        check on description ("REQUEST_REVIEW_DECISION:") was removed because
        any unrelated task whose description happened to mention that token
        (docs, code about the review system, prompts) was being misclassified.
        """
    title = (task.get('title') or '').strip().lower()
    return title == runtime.REQUEST_REVIEW_TASK_TITLE.lower()


# Review agents only see the memory content embedded in this prompt. Handing
# them a truncated excerpt of a long-lived document and then requiring a
# full-field rewrite destroys the document (proven: studio notebook
# 0503c568 v13->v14, 7200->493 chars). Document-sized memories are therefore
# context-only for review, never mandatory update targets.
_REVIEW_MAX_INLINE_MEMORY_CHARS = 2000


def _review_updatable_memories(linked_memories: list[dict]) -> list[dict]:
    """Return linked memories that a review agent may update directly.

    Goal milestones are transitioned by the request repository when the
    request completes. Requiring review agents to rewrite goal metadata risks
    replacing the complete milestone list with a partial update.

    Document-sized memories are excluded for the same reason: a review agent
    cannot safely reproduce content it only sees as a prompt excerpt.

    Memories the review session does not own are excluded too. The review runs
    under a user-scoped credential (``memory_scope=user``), and ``update_memory``
    refuses a memory whose owner is someone else. Demanding that update would
    ask the reviewer to do something structurally impossible, and the daemon's
    attestation check would then send the request back for rework the task
    agent cannot fix — burning a rework slot on the reviewer's credential.
    ``owned_by_caller`` is carried on the link by the API's memory-access
    filter; absence preserves the historical behaviour for callers that build
    links directly.
    """
    return [
        memory
        for memory in linked_memories
        if memory.get("memory_type") != "goal"
        and len(memory.get("content") or "") <= _REVIEW_MAX_INLINE_MEMORY_CHARS
        and memory.get("owned_by_caller") is not False
    ]


#: Tools the MANDATORY MEMORY UPDATE STEP cannot be satisfied without.
_REVIEW_REQUIRED_MEMORY_TOOLS = ("get_memory", "update_memory")

#: Every Lucent tool the request-review gate names as a required action.
#: The review prompt (:func:`_create_request_review_task`) and the
#: ``request-review`` agent definition instruct the reviewer to call these; a
#: gate that names a tool the session cannot reach would force a verdict the
#: reviewer is structurally unable to support. ``test_request_review_gate_
#: composition`` pins that each is registered on the MCP server, that the
#: task carrier resolves them, and that the agent definition cannot drift past
#: this set without failing.
_REVIEW_GATE_TOOLS = (
    "create_memory",
    "get_memory",
    "link_task_memory",
    "log_task_event",
    "record_task_output",
    "search_memories",
    "send_handoff",
    "store_user_file",
    "update_goal_milestone",
    "update_memory",
)

#: Phrases a runtime uses when it refuses a tool the session never allowlisted.
#: Claude Code's ``... but you haven't granted it yet.`` is emitted by the CLI,
#: not by Lucent, so there is no in-repo constant to import and compare against.
_TOOL_REFUSAL_PHRASES = (
    "haven't granted it yet",
    "has not been granted",
    "permission-denied",
    "permission denied",
)

#: Engine-qualified names for Lucent's own tools. These only appear when a
#: runtime is naming the exact call it refused — a reviewer writing prose about
#: a task's permission problem would say ``update_memory``, not
#: ``mcp__memory-server__update_memory`` — so matching them keeps a report
#: *about* someone else's denial from being read as this review's denial.
_REVIEW_MEMORY_TOOL_HINTS = (
    "mcp__memory-server__",
    "memory-server-",
)


def review_memory_tools_granted(mcp_config: dict | None) -> bool:
    """Whether a composition's MCP config can serve the mandatory memory step.

    ``tools`` is Lucent's own per-server allowlist (see ``lucent.tool_policy``);
    ``["*"]`` is the wildcard every dispatched task is given. A composition with
    no memory-server block, or one that excludes the update tools, cannot
    perform the step no matter what the review prompt demands.
    """
    server = (mcp_config or {}).get("memory-server")
    if not isinstance(server, dict):
        return False
    tools = server.get("tools")
    if not isinstance(tools, list) or not tools:
        return False
    if "*" in tools:
        return True
    return all(name in tools for name in _REVIEW_REQUIRED_MEMORY_TOOLS)


def review_memory_tools_refused(text: str | None) -> bool:
    """Whether review output shows the runtime refusing a memory tool call."""
    lowered = (text or "").lower()
    if not any(phrase in lowered for phrase in _TOOL_REFUSAL_PHRASES):
        return False
    return any(hint in lowered for hint in _REVIEW_MEMORY_TOOL_HINTS)


def review_memory_step_blocked(
    *,
    mcp_config: dict | None,
    review_output: str | None,
    updatable_memories: list[dict],
) -> bool:
    """Whether the mandatory memory step was impossible for THIS composition.

    This is the distinction the review path has been missing: "linked memories
    existed and the reviewer updated them" (fine), "linked memories existed and
    the reviewer skipped them" (the reviewer's own failure — stays visible and
    is rejected), and "linked memories existed but this composition could never
    have written them" (nothing the task agent did, and nothing the reviewer
    could remedy).

    Only the third case returns True. It is detected two ways because the two
    failure modes differ: the composition may carry no usable memory tool at
    all, or it may carry one that the engine/runtime never allowlisted — the
    latter leaves the composition looking healthy and only shows up as refusals
    in the review's own output.
    """
    if not updatable_memories:
        return False
    if not review_memory_tools_granted(mcp_config):
        return True
    return review_memory_tools_refused(review_output)


def _parse_review_decision(daemon, text: str) -> dict:
    """Parse review output into a structured decision.

        Accepted formats:
        - REQUEST_REVIEW_DECISION: APPROVED|NEEDS_REWORK
        - Decision: APPROVED|NEEDS_REWORK
        Plus optional sections:
        - TASK_IDS_TO_REWORK: <id1>, <id2>, ...
        - FEEDBACK: ...
        - MEMORIES_UPDATED: <id1>, <id2>, ... | none
        """
    raw = (text or '').strip()
    decision = None
    recognized = False
    m = runtime.re.search('(?:REQUEST_REVIEW_DECISION|DECISION)\\s*:\\s*(APPROVED|NEEDS_REWORK)', raw, flags=runtime.re.IGNORECASE)
    if m:
        decision = m.group(1).upper()
        recognized = True
    task_ids: list[str] = []
    mt = runtime.re.search('TASK_IDS_TO_REWORK\\s*:\\s*(.+?)(?:\\n[A-Z_ ]+\\s*:|\\Z)', raw, flags=runtime.re.IGNORECASE | runtime.re.DOTALL)
    if mt:
        candidates = runtime.re.split('[\\s,]+', mt.group(1).strip())
        task_ids = [c.strip().strip('[](){}') for c in candidates if c.strip() and runtime.re.fullmatch('[0-9a-fA-F-]{8,64}', c.strip().strip('[](){}'))]
    mf = runtime.re.search('FEEDBACK\\s*:\\s*(.+?)(?:\\n[A-Z_ ]+\\s*:|\\Z)', raw, flags=runtime.re.IGNORECASE | runtime.re.DOTALL)
    feedback = (mf.group(1).strip() if mf else raw)[:10000]
    memories_updated: list[str] = []
    mm = runtime.re.search('MEMORIES_UPDATED\\s*:\\s*(.+?)(?:\\n[A-Z_ ]+\\s*:|\\Z)', raw, flags=runtime.re.IGNORECASE | runtime.re.DOTALL)
    if mm:
        blob = mm.group(1).strip()
        if blob.lower() not in ('none', 'n/a', '-', ''):
            candidates = runtime.re.split('[\\s,]+', blob)
            memories_updated = [c.strip().strip('[](){}') for c in candidates if runtime.re.fullmatch('[0-9a-fA-F-]{8,64}', c.strip().strip('[](){}'))]
    return {'decision': decision, 'task_ids': task_ids, 'feedback': feedback, 'recognized': recognized, 'memories_updated': memories_updated}


async def _find_review_agent_type(daemon, org_id: str, requesting_user_id: str) -> tuple[str | None, str]:
    """Choose request-level review agent type with fallback."""
    primary = runtime.REQUEST_REVIEW_AGENT_TYPE
    fallback = runtime.REQUEST_REVIEW_FALLBACK_AGENT_TYPE
    primary_agent = await runtime.load_accessible_agent(org_id=org_id, requester_user_id=requesting_user_id, agent_type=primary)
    if primary_agent:
        return (primary, 'primary')
    fallback_agent = await runtime.load_accessible_agent(org_id=org_id, requester_user_id=requesting_user_id, agent_type=fallback)
    if fallback_agent:
        runtime.log(f"Request review fallback: using '{fallback}' because '{primary}' is unavailable", 'WARN')
        return (fallback, 'fallback')
    return (None, 'none')


async def _resolve_review_requesting_user_id(daemon, *, org_id: str, requester_user_id: str) -> str:
    """Route daemon-owned review work to a human owner/admin for Handoffs."""
    from daemon.db_scope import connect_scoped

    try:
        conn = await connect_scoped(runtime.DATABASE_URL, organization_id=org_id, user_id=requester_user_id)
    except Exception as e:
        runtime.log(f'Review requester resolution DB connect failed: {e}', 'WARN')
        return requester_user_id
    try:
        requester = await DaemonRepository(conn).get_review_requester(
            requester_user_id,
            org_id,
        )
        if not requester:
            return requester_user_id
        req_ext = requester['external_id'] or ''
        req_is_daemon = requester['role'] == 'daemon' or req_ext == 'daemon-service' or req_ext.startswith('daemon-service:')
        if not req_is_daemon:
            return requester_user_id
        human = await DaemonRepository(conn).get_review_human_owner(org_id)
        if human:
            runtime.log(f"Review request owned by daemon user {requester_user_id[:8]}; routing review/Handoffs to human {human['id'][:8]}")
            return str(human['id'])
        return requester_user_id
    except Exception as e:
        runtime.log(f'Review requester resolution failed: {e}', 'WARN')
        return requester_user_id
    finally:
        await conn.close()


async def _create_request_review_task(daemon, request_id: str, request_data: dict) -> dict | None:
    """Create a review task when a request enters review state."""
    tasks = request_data.get('tasks', []) or []
    review_tasks = [t for t in tasks if daemon._is_request_review_task(t)]
    # A review judges finished output. If any sibling is still executing, the
    # review would read a partial result set and could approve work that has
    # not happened yet — the exact shape of a production auto-approval made
    # while one of two tasks was still running. Deferring is safe rather than a
    # stall: the dispatch loop calls this again on its next pass, and the
    # request cannot leave `review` on its own while a task still holds a claim.
    in_flight = [
        t
        for t in tasks
        if not daemon._is_request_review_task(t)
        and t.get('status') in ('claimed', 'running')
    ]
    if in_flight:
        runtime.log(
            f'Request {request_id[:8]} is in `review` but '
            f'{len(in_flight)} task(s) are still executing; deferring review '
            'until the work settles.',
            'WARN',
        )
        return None
    if any((t.get('status') in ('pending', 'planned', 'claimed', 'running') for t in review_tasks)):
        return None
    manual_review_tasks = [t for t in review_tasks if t.get('status') == 'needs_review']
    if manual_review_tasks:
        runtime.log(
            f'Request {request_id[:8]} remains in `review` with '
            f'{len(manual_review_tasks)} review task(s) awaiting a manual decision.',
            'WARN',
        )
        return None
    completed_reviews = [t for t in review_tasks if t.get('status') == 'completed']
    if completed_reviews:
        # The review already ran and its decision is on the task row. Do NOT
        # create a second review task — that re-runs an LLM review for a
        # verdict that already exists, and loops forever for any review whose
        # output could not be parsed. The decision is applied by
        # `reconcile_request_statuses` (case 3), which finishes the recorded
        # APPROVED/NEEDS_REWORK, or flags the request for a human when the
        # recorded output has no usable decision.
        runtime.log(
            f'Request {request_id[:8]} remains in `review` after '
            f'{len(completed_reviews)} completed review task(s); the recorded '
            'decision is applied by status reconciliation.',
            'WARN',
        )
        return None
    org_id = str(request_data.get('organization_id', ''))
    requester = request_data.get('created_by')
    if not requester or not org_id:
        runtime.log(f'Request {request_id[:8]} in review but missing created_by/org_id; manual review needed', 'WARN')
        return None
    requesting_user_id = await daemon._resolve_review_requesting_user_id(org_id=org_id, requester_user_id=str(requester))
    agent_type, mode = await daemon._find_review_agent_type(org_id, requesting_user_id)
    if not agent_type:
        runtime.log(f'Request {request_id[:8]} has no accessible review agent; manual review required', 'WARN')
        return None
    outcome = await daemon._maybe_decision_gate(request_id, request_data)
    if outcome.auto_approve:
        review_task = await runtime.RequestAPI.create_task(
            request_id=request_id,
            title=runtime.REQUEST_REVIEW_TASK_TITLE,
            agent_type=agent_type,
            description=(
                'Post-completion review resolved by decision-model pre-screen. '
                'No LLM review session was required.\n\n'
                f'{pass_note(outcome)}\n\n'
                'If this record is dispatched anyway (e.g. the auto-resolution '
                'claim was lost), perform the ordinary post-completion review '
                'and treat the pre-screen above as advisory.'
            ),
            sequence_order=10000000,
            requesting_user_id=requesting_user_id,
        )
        if not review_task:
            runtime.log(f'Failed to create review task for request {request_id[:8]}; falling back to standard review', 'WARN')
        else:
            resolved = await _auto_resolve_review_task(daemon, review_task, request_id, outcome)
            if resolved:
                review_task['_decision_gate_auto_resolved'] = True
                await runtime.RequestAPI.add_event(
                    str(review_task.get('id')),
                    'decision_gate_pre_screen',
                    'Decision pre-screen passed; request auto-completed without an LLM review.',
                    outcome.metadata(),
                )
            else:
                runtime.log(
                    f'Request {request_id[:8]} pre-screen auto-resolution lost the claim race; '
                    'review task left for the ordinary LLM review path',
                    'WARN',
                )
            return review_task
    non_review_tasks = [t for t in tasks if not daemon._is_request_review_task(t)]
    done_tasks = [t for t in non_review_tasks if t.get('status') in ('completed', 'failed', 'cancelled', 'short_circuited')]
    task_summaries = []
    task_summary_chars = 0
    review_context_budget = runtime.REQUEST_REVIEW_CONTEXT_CHAR_BUDGET
    for idx, t in enumerate(done_tasks, 1):
        tid = str(t.get('id', ''))
        status = t.get('status', 'unknown')
        title = t.get('title', 'Untitled')
        result_source = t.get('result') or t.get('error') or ''
        result = runtime._truncate_for_context(result_source, runtime.REQUEST_REVIEW_TASK_RESULT_CHAR_BUDGET, label='review task result')
        if not result:
            result = '(no output)'
        outputs = t.get('outputs') or []
        if outputs:
            output_lines = []
            for output in outputs[:10]:
                output_lines.append(f"     - [{output.get('output_type', 'link')}] {output.get('title', 'Untitled output')} url={output.get('url') or 'n/a'} external_id={output.get('external_id') or 'n/a'}")
            outputs_text = '\n   recorded outputs:\n' + '\n'.join(output_lines)
        else:
            outputs_text = '\n   recorded outputs: (none)'
        summary_text = f'{idx}. [{status}] {title}\n   task_id: {tid}\n   output:\n{result}{outputs_text}'
        if task_summary_chars + len(summary_text) > review_context_budget:
            remaining = review_context_budget - task_summary_chars
            if remaining > 10000:
                task_summaries.append(runtime._truncate_for_context(summary_text, remaining, label='request review task summaries'))
            task_summaries.append(f'[Additional task outcomes omitted because request review context exceeded {review_context_budget:,} characters. Reviewers should fetch full task details before approving if the omitted work affects the decision.]')
            break
        task_summaries.append(summary_text)
        task_summary_chars += len(summary_text)
    if not task_summaries:
        task_summaries.append('No terminal tasks found.')
    dep_policy = request_data.get('dependency_policy', 'strict')
    failed_count = sum((1 for t in non_review_tasks if t.get('status') == 'failed'))
    cancelled_count = sum((1 for t in non_review_tasks if t.get('status') == 'cancelled'))
    incomplete_note = ''
    if dep_policy == 'permissive' and (failed_count > 0 or cancelled_count > 0):
        incomplete_note = '\n\nNOTE: dependency_policy is permissive and some tasks are incomplete/failed. Account for this in your review and require rework if needed.'
    short_circuited_count = sum(
        1 for t in non_review_tasks if t.get('status') == 'short_circuited'
    )
    gated_note = ''
    if short_circuited_count:
        # A gate stop is a successful decision: the gating task completed and
        # deliberately did not act, so the tasks behind it were short-circuited
        # rather than failing or being cancelled. Without this note the review
        # would read "(no output)" rows as missing work and send a legitimately
        # gated request back for rework.
        gated_note = (
            f'\n\nNOTE: This flow was gated. {short_circuited_count} downstream '
            'task(s) were short-circuited because the gating task\'s gate '
            'decision was to stop. The gating task completed successfully and '
            'no downstream action was taken or expected. Do not treat the '
            'short-circuited tasks as missing work; approve unless the gate '
            'decision itself was wrong.'
        )
    target_repo = request_data.get('target_repo') or ''
    target_paths = request_data.get('target_paths') or []
    target_section = """\n\n=== RESEARCH DELIVERY REQUIREMENT ===
If the original request asks for research, investigation, analysis, or a recommendation based on gathered findings, do not approve based only on narrative task output or review feedback. Before approving, ensure the findings are delivered through the appropriate durable user-facing channel:
- Create a handoff with `send_handoff` when the investigation may need follow-up questions, a user decision, or further discussion. Summarize findings, remaining uncertainty, and the useful next question or decision, with request/task references.
- Create or update a file when the findings have an obvious documentation home, such as a project document, research report, decision record, or a named documentation file. Ensure it is recorded as a task output when needed so it is visible from Activity.
Memories and review prose do not satisfy this requirement. If the research outcome has neither a handoff nor a file, return NEEDS_REWORK and instruct the task agent to create the appropriate deliverable.
=== END RESEARCH DELIVERY REQUIREMENT ==="""
    if target_repo or target_paths:
        target_section += f"\n\nTarget persistence scope:\n- target_repo: {target_repo or 'unspecified'}\n- target_paths: {target_paths or []}\nIf this request produced docs/files/reports intended for the target repository, do not approve unless the task outputs show actual durable repo changes (paths plus commit/URL or equivalent recorded artifact)."
    linked_memories = await runtime.RequestAPI.get_request_memories(request_id)
    updatable_memories = _review_updatable_memories(linked_memories)
    prescreen_block = pre_screen_text(outcome)
    if prescreen_block:
        prescreen_block = '\n\n' + prescreen_block
    goal_memories = [
        memory for memory in linked_memories if memory.get("memory_type") == "goal"
    ]
    memory_section = ''
    if goal_memories:
        memory_section += (
            "\n\nLinked goal memories are context only. Do NOT call "
            "`update_memory` on them or alter goal metadata; the request "
            "repository completes the target milestone after approval.\n"
        )
    protected_memories = [
        memory
        for memory in linked_memories
        if memory.get("memory_type") != "goal"
        and len(memory.get("content") or "") > _REVIEW_MAX_INLINE_MEMORY_CHARS
    ]
    if protected_memories:
        protected_lines = [
            f"- Memory ID: {mem['memory_id']}, relation: {mem['relation']}, "
            f"type: {mem.get('memory_type', 'unknown')}, "
            f"{len(mem.get('content') or '')} characters"
            for mem in protected_memories
        ]
        memory_section += (
            '\n\nLinked document memories (CONTEXT ONLY — do NOT call `update_memory` on them):\n'
            + '\n'.join(protected_lines)
            + '\nThese memories are too long to reproduce in this prompt, and rewriting one from an excerpt would destroy its content. Leave them untouched; record any needed change in the FEEDBACK section instead.\n'
        )
    foreign_memories = [
        memory
        for memory in linked_memories
        if memory.get("memory_type") != "goal"
        and len(memory.get("content") or "") <= _REVIEW_MAX_INLINE_MEMORY_CHARS
        and memory.get("owned_by_caller") is False
    ]
    if foreign_memories:
        foreign_lines = [
            f"- Memory ID: {mem['memory_id']}, relation: {mem['relation']}, "
            f"type: {mem.get('memory_type', 'unknown')}"
            for mem in foreign_memories
        ]
        memory_section += (
            '\n\nLinked memories owned by another user '
            '(CONTEXT ONLY — do NOT call `update_memory` on them):\n'
            + '\n'.join(foreign_lines)
            + '\nThis review session cannot write these memories and must not '
            'list them in MEMORIES_UPDATED. Record any needed change in the '
            'FEEDBACK section instead.\n'
        )
    if updatable_memories:
        mem_lines = []
        mem_id_list = []
        for mem in updatable_memories:
            mem_id_list.append(str(mem['memory_id']))
            mem_lines.append(f"- Memory ID: {mem['memory_id']}, relation: {mem['relation']}, type: {mem.get('memory_type', 'unknown')}\n  Content: {mem.get('content', '')}\n  Status: {mem.get('status', 'unknown')}")
        memory_section += '\n\nLinked Memories (MANDATORY UPDATE TARGETS):\n' + '\n'.join(mem_lines) + "\n\n=== MANDATORY MEMORY UPDATE STEP — DO NOT SKIP ===\nBefore you emit REQUEST_REVIEW_DECISION below, you MUST call `update_memory` on EVERY memory listed above. This is a hard precondition for emitting any decision — not a suggestion, not a best practice, not 'if relevant'. The memory update IS part of the review work. A review that skips it is incomplete and will be rejected by the daemon.\n\nPRESERVE EXISTING CONTENT (REQUIRED): call `get_memory` first and compose `content` as the memory's CURRENT content plus your appended update. Never rewrite, summarize, shorten, or paraphrase the existing text — a review update must be append-only. Pass `expected_version` with the version you read so a concurrent write fails loudly instead of being silently overwritten.\n\nRequired calls (one per linked memory):\n" + '\n'.join((f'  - get_memory(memory_id="{mid}"), then update_memory(memory_id="{mid}", expected_version=<version read>, content=<current content + append>, ...)' for mid in mem_id_list)) + '\n\nFor other memory types: append any relevant new information from the task results, or call update_memory with a no-op note explaining why no substantive change was needed.\n\nAfter calling update_memory for each linked memory, also call `link_task_memory` to attach any NEW memories created by tasks back to this request.\n\nIn the FEEDBACK section of your decision block below, you MUST include a line of the form:\n  MEMORIES_UPDATED: <comma-separated memory IDs you called update_memory on>\nIf this line is missing or doesn\'t list every required memory ID, the daemon will treat the review as incomplete and re-queue it.\n=== END MANDATORY STEP ===\n'
    review_description = f"""Perform post-completion request review.\n\nYou are validating whether the request outcomes satisfy the original request goals AND propagating those outcomes into linked memories.\n\nOriginal request title: {request_data.get('title', '')}\nOriginal request description:\n{request_data.get('description', '')}\n\n{target_section}\n\nTask outcomes:\n{chr(10).join(task_summaries)}{incomplete_note}{gated_note}{memory_section}{prescreen_block}\n\n=== OUTPUT ARTIFACT REVIEW ===\nEach task may include a 'recorded outputs' list. These are the user-visible deliverables shown in the Activity UI: GitHub PRs/issues, emails, docs, files, deployments, memories, or generic artifacts.\nDurable persistence is mandatory for external artifacts: if the request asked for repository documentation/files or named a target_repo, narrative markdown in the task result is insufficient. Require concrete changed file paths and a commit/URL (or an explicit BLOCKED result explaining missing write capability).\nBefore approving, verify that every deliverable mentioned in task output has a corresponding recorded output. Plain URLs in task results are auto-extracted by Lucent, but non-URL deliverables such as sent emails, created documents identified only by provider ID, or files stored in an external system may require an explicit `record_task_output` call.\nIf a deliverable is missing and you have enough task_id/title/url or external_id/provider information, call `record_task_output` before approving. If you cannot identify the missing deliverable precisely, return NEEDS_REWORK and ask the task agent to record the output.\n=== END OUTPUT ARTIFACT REVIEW ===\n\n=== SETUP/CONFIGURATION BLOCKER HANDOFFS ===\nBefore deciding APPROVED or NEEDS_REWORK, check whether task output reports a legitimate environment, setup, credential, permission, dependency, or configuration blocker that prevented useful completion. Examples include missing API keys, inaccessible services, invalid local configuration, unavailable MCP servers, sandbox provisioning failures, missing repo permissions, or dependency installation failures that the task agent could not reasonably fix.\nWhen a task was blocked by a user- or environment-actionable issue and reported what was attempted clearly, call `send_handoff` before emitting REQUEST_REVIEW_DECISION. The handoff must explain what was attempted, what blocked progress, why Lucent could not resolve it autonomously, and exactly what the user may need to configure or verify next. Include request/task references when IDs are available, set `requires_response=true` only if Lucent needs an answer before continuing, and use a stable `dedupe_key` like `review-blocker:<request-id>:<task-id-or-topic>`. A narrative-only handoff section in your final output is not enough; you must call `send_handoff` so the user sees a Handoffs item.\nApprove with a blocker handoff only when the blocker is external and the task's report is clear enough for the user to act on. Return NEEDS_REWORK when the task merely blames setup/configuration without evidence, attempted actions, or actionable remediation detail.\n=== END SETUP/CONFIGURATION BLOCKER HANDOFFS ===\n\nReturn your decision in this exact machine-readable shape (emit it ONLY after completing all mandatory memory updates above):\nREQUEST_REVIEW_DECISION: APPROVED|NEEDS_REWORK\nTASK_IDS_TO_REWORK: <comma-separated task ids, optional when approved>\nFEEDBACK: <actionable rationale and correction guidance>\nMEMORIES_UPDATED: <comma-separated memory IDs you called update_memory on; use "none" only when no Linked Memories section was provided>\nHANDOFF_SENT: <handoff URL/id if you called send_handoff, or "none">"""
    try:
        review_model, review_model_reason = await runtime._select_model_for_user(
            user_id=requesting_user_id,
            org_id=org_id,
            agent_type=agent_type,
            title=runtime.REQUEST_REVIEW_TASK_TITLE,
            description=review_description,
            explicit_model=runtime.REQUEST_REVIEW_MODEL or None,
        )
    except runtime.ModelAccessDeniedError as exc:
        runtime.log(
            f"Request {request_id[:8]} review model dispatch denied: {exc}",
            "WARN",
        )
        return None
    review_task = await runtime.RequestAPI.create_task(request_id=request_id, title=runtime.REQUEST_REVIEW_TASK_TITLE, agent_type=agent_type, description=review_description, sequence_order=10000000, model=review_model, requesting_user_id=requesting_user_id)
    if review_task:
        if outcome.verdict != 'skipped' and prescreen_block:
            await runtime.RequestAPI.add_event(
                str(review_task.get('id')),
                'decision_gate_findings',
                f'Decision pre-screen flagged {len(outcome.failed)} item(s) before review.',
                outcome.metadata(),
            )
        runtime.log(f"Request {request_id[:8]} moved to review; created review task {str(review_task.get('id', ''))[:8]} agent={agent_type} mode={mode} model={review_model} ({review_model_reason})")
    else:
        runtime.log(f'Failed to create review task for request {request_id[:8]}; manual review required', 'WARN')
    return review_task


async def _ensure_request_review_tasks(self) -> None:
    """Ensure each request in review has a queued review task."""
    review_requests = await runtime.RequestAPI.list_requests_in_review()
    if not review_requests:
        return
    for req in review_requests:
        req_id = str(req.get('id', ''))
        status = req.get('status')
        if not req_id or status != 'review':
            continue
        full = await runtime.RequestAPI.get_request(req_id)
        if not full:
            continue
        created = await self._create_request_review_task(req_id, full)
        if created:
            auto_resolved = created.pop('_decision_gate_auto_resolved', None)
            detail = (
                'Auto-created review task, auto-resolved by decision-model pre-screen'
                if auto_resolved
                else f'Auto-created review task for request {req_id[:8]}'
            )
            await runtime.RequestAPI.add_event(str(created.get('id')), 'request_review_started', detail)


async def _process_request_review_task(daemon, task: dict, review_result: str) -> None:
    """Process the internal review decision and finalize the request.

        The internal review is a self-check: did the work accomplish what was
        requested?  APPROVED → auto-complete the request.  NEEDS_REWORK →
        transition to needs_rework so the daemon retries.

        Human review (the review queue UI) is a separate concept — it is only
        for autonomous actions that require human sign-off, not for the
        standard post-completion quality check handled here.
        """
    request_id = str(task.get('request_id', ''))
    if not request_id:
        return
    request_data = await runtime.RequestAPI.get_request(request_id)
    if not request_data:
        return
    parsed = daemon._parse_review_decision(review_result or '')
    decision = parsed['decision']
    feedback = parsed['feedback']
    task_ids = parsed['task_ids']
    recognized = bool(parsed.get('recognized'))
    if not recognized:
        runtime.log(f'Request review output for {request_id[:8]} not parseable; manual review required', 'WARN')
        await runtime.RequestAPI.add_event(str(task['id']), 'request_review_parse_error', 'Could not parse review decision; manual review required.', {'recommendation': 'UNPARSEABLE', 'feedback': feedback[:1000]})
        await runtime.RequestAPI.update_request_status(request_id, 'review')
        return
    linked_memories = await runtime.RequestAPI.get_request_memories(request_id)
    updatable_memories = _review_updatable_memories(linked_memories)
    # A review whose composition could not write the mandatory memory updates is
    # not a usable verdict: the reviewer saw a defect it was structurally unable
    # to fix, and bouncing that to the task agent charges the wrong agent and
    # burns its rework budget (observed live: a request spent its whole budget on
    # exactly this). Park it for a person with a distinct marker instead. The
    # reviewer's own findings are preserved verbatim in the event, so nothing it
    # discovered is lost.
    if review_memory_step_blocked(
        mcp_config=getattr(runtime, 'MCP_CONFIG', None),
        review_output=review_result,
        updatable_memories=updatable_memories,
    ):
        await runtime.RequestAPI.add_event(
            str(task['id']),
            'request_review_memory_update_blocked',
            'Review cannot perform its mandatory memory update: this session was '
            'composed without a usable memory tool. Not sent back to the task '
            'agent — it had nothing to do with the failure. Manual review required.',
            {
                'recommendation': decision,
                'linked_memory_ids': [str(m['memory_id']) for m in updatable_memories],
                'memories_updated': parsed.get('memories_updated', []),
                'task_ids_to_rework': task_ids,
                'feedback': feedback[:1500],
            },
        )
        await runtime.RequestAPI.update_request_status(request_id, 'review')
        runtime.log(
            f'Request {request_id[:8]} review could not update '
            f'{len(updatable_memories)} linked memory/memories (no memory tool in '
            'composition); awaiting manual review',
            'WARN',
        )
        return
    if decision == 'APPROVED':
        if updatable_memories:
            expected_ids = {str(m['memory_id']) for m in updatable_memories}
            attested_ids = {mid.lower() for mid in parsed.get('memories_updated', [])}
            missing = sorted((eid for eid in expected_ids if eid.lower() not in attested_ids))
            if missing:
                await runtime.RequestAPI.add_event(str(task['id']), 'request_review_memory_update_missing', f"Review approved without attesting to required memory updates. Missing MEMORIES_UPDATED entries for: {', '.join((m[:8] for m in missing))}.", {'expected_memory_ids': sorted(expected_ids), 'attested_memory_ids': sorted(attested_ids), 'missing_memory_ids': missing})
                await runtime.RequestAPI.update_request_status(request_id, 'needs_rework')
                runtime.log(f'Request {request_id[:8]} review APPROVED but missing memory updates for {len(missing)} memory/memories; sent back for rework', 'WARN')
                return
        await runtime.RequestAPI.add_event(str(task['id']), 'request_review_approved', 'Internal review: APPROVED. Auto-completing request.', {'recommendation': decision, 'feedback': feedback[:1500], 'memories_updated': parsed.get('memories_updated', [])})
        await runtime.RequestAPI.update_request_status(request_id, 'completed')
        runtime.log(f'Request {request_id[:8]} internal review APPROVED — completed')
        return
    await runtime.RequestAPI.add_event(str(task['id']), 'request_review_needs_rework', 'Internal review: NEEDS_REWORK. Sending back for revision.', {'recommendation': decision, 'feedback': feedback[:1500], 'task_ids_to_rework': task_ids})
    requeued_ids: list[str] = []
    for task_id in task_ids:
        if task_id == str(task.get('id')):
            continue
        requeued = await runtime.RequestAPI.requeue_completed_task_for_rework(
            task_id, feedback
        )
        if requeued:
            requeued_ids.append(task_id)
    if requeued_ids:
        runtime.log(
            f'Request {request_id[:8]} internal review NEEDS_REWORK — '
            f'requeued {len(requeued_ids)} task(s) for revision'
        )
        return
    await runtime.RequestAPI.update_request_status(request_id, 'needs_rework')
    runtime.log(
        f'Request {request_id[:8]} internal review NEEDS_REWORK but no '
        'completed task could be requeued',
        'WARN',
    )


async def _handle_review_task_failure(
    daemon, task: dict, reason: str, review_result: str | None = None
) -> None:
    """Do not hard-fail a request when the review task itself fails.

        Keep the review task in needs_review with its original result intact
        and leave the request available for a human review decision.
        """
    task_id = str(task.get('id', ''))
    request_id = str(task.get('request_id', ''))
    note = f'Automatic request review failed; manual review required.\n\nReason: {reason}'
    try:
        await runtime.RequestAPI.mark_task_needs_review(
            task_id,
            note,
            instance_id=daemon.instance_id,
            result=review_result,
        )
    except TypeError:
        await runtime.RequestAPI.mark_task_needs_review(task_id, note)
    if request_id:
        await runtime.RequestAPI.update_request_status(request_id, 'review')
    await runtime.RequestAPI.add_event(task_id, 'request_review_manual_required', note[:1500])
    runtime.log(f'Review task {task_id[:8]} failed non-fatally; request {request_id[:8]} awaiting manual review', 'WARN')


async def _repair_structured_output(
    daemon,
    task_id: str,
    original_result: str,
    output_contract: dict | None,
    model: str,
    organization_id: str,
    user_id: str,
) -> str | None:
    """Ask a model to reformat output to match the task's JSON Schema contract."""
    if not output_contract:
        return None
    schema = output_contract.get('json_schema', {})
    schema_str = runtime.json.dumps(schema, indent=2)
    repair_prompt = f"The following agent response was supposed to include structured output matching a JSON Schema, but validation failed.\n\nSchema:\n```json\n{schema_str}\n```\n\nOriginal response (first 10000 chars):\n{(original_result or '')[:10000]}\n\nExtract relevant data from the response and produce a valid JSON object matching the schema. Wrap it in <task_output> tags.\n\n<task_output>\n{{...your JSON here...}}\n</task_output>"
    try:
        return await daemon.run_session(
            f'repair-{task_id[:8]}',
            'You are a data extraction assistant. Extract structured data from text and format it as JSON matching the given schema. Output ONLY the <task_output> block.',
            repair_prompt,
            model=model,
            audit_context={
                "source": "daemon.output_repair",
                "organization_id": organization_id,
                "user_id": user_id,
                "task_id": task_id,
            },
        )
    except Exception as exc:
        runtime.log(f'Repair session failed for {task_id[:8]}: {exc}', 'WARN')
        return None
