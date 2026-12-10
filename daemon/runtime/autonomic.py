"""Autonomic learning capabilities."""

from __future__ import annotations

import json


class AutonomicMixin:
    """Runs the daemon's legacy/manual autonomic maintenance operations."""

    async def run_autonomic(self):
        """Retained compatibility entrypoint for retired consolidation work."""
        from daemon.runtime.module_proxy import runtime

        runtime.log(
            "Technical memory consolidation is retired — duplicate file-scoped "
            "technical memories are rejected at create/update time."
        )

    async def run_learning_extraction(self):
        """Process recent results and feedback into reusable lessons."""
        from daemon.runtime.has_work_gate import evaluate_org_gate
        from daemon.runtime.module_proxy import runtime

        gate = await evaluate_org_gate(
            org_id=await self._get_daemon_org_id(),
            builtin_key="learning_extraction",
        )
        if not gate.allows_session:
            runtime.log(
                json.dumps(
                    gate.skip_payload(session="autonomic-learning"), sort_keys=True
                )
            )
            return

        runtime.log("Running autonomic: learning extraction")
        try:
            system_message = await runtime.build_subagent_prompt(
                "reflection",
                "Learning extraction pass — process recent daemon-results and feedback into reusable lessons.",
                "This is an autonomic background task. Follow the learning-extraction skill instructions.",
            )
        except runtime.AgentNotFoundError:
            runtime.log("No approved 'reflection' agent — skipping learning extraction", "WARN")
            return

        await self.run_session(
            "autonomic-learning",
            system_message,
            (
                "Run the learning extraction pipeline from the learning-extraction skill. "
                "Core principle: INTEGRATE, don't accumulate. Lessons get folded into "
                "existing memories, not stored as standalone 'Lesson:' entries. "
                "If the lesson reveals missing capability or bad behavior, create a "
                "human-reviewed activation artifact: a proposed agent/skill/hook or a "
                "follow-up request for grants, definition updates, or built-in/source-code "
                "changes.\n\n"
                "1. Search for memories tagged 'daemon-result' or 'rejection-lesson' or "
                "'feedback-rejected' or 'validated' that do NOT have the "
                "'lesson-extracted' tag. Cap at 10.\n"
                "2. For each non-routine experience, find the existing memory or skill "
                "that this lesson is ABOUT.\n"
                "3. Update that existing memory with the new knowledge. If no related "
                "memory exists, create ONE well-scoped technical or experience memory. "
                "Reusable workflows belong in skills.\n"
                "4. Mark a processed source memory with 'lesson-extracted' only when "
                "you own it. Read its `username`/`user_id` from the search or "
                "get_memory result: if it matches the current effective user, call "
                "update_memory with the existing tags plus 'lesson-extracted'. If it "
                "does not match, do NOT call update_memory — it is owner-only and the "
                "write deterministically fails with 'Permission denied: only the owner "
                "can update this memory'. List the processed source IDs in your task "
                "result instead; that is the durable record. Never retry an "
                "owner-permission rejection.\n"
                "5. Delete source experience memories that are now redundant.\n"
                "6. Review repeated tool failures with analyze_tool_failure_patterns. "
                "For confirmed patterns, check pending proposals for the same subject "
                "before filing anything: update an equivalent pending proposal or do "
                "nothing, propose only a genuinely new subject, and do not re-propose a "
                "rejected subject without materially new evidence. Then read the returned "
                "outcome: 'existing' or 'updated' means it is already pending — stop; "
                "'suppressed' means it was rejected before — resubmit only with evidence "
                "the rejection did not consider.\n\n"
                "STRICT RULES:\n"
                "- NEVER create standalone 'Lesson:' or 'Learning Extraction Run' memories.\n"
                "- NEVER create a new memory if an existing one covers the same scope — update it.\n"
                "- The total memory count must go DOWN or stay the same, never up.\n"
                "- Prefer update_memory and delete_memory. Only use create_memory for genuine gaps.\n"
                "- Skip runtime heartbeat or telemetry records.\n"
                "- NEVER propose the same subject twice; search pending proposals first. "
                "Proposing an idea that is already pending, or already rejected without "
                "new evidence, is a failure — not diligence.\n"
                "- NEVER treat capability requests as documentation-only work.\n"
                "- NEVER grant yourself access to runtime powers."
            ),
        )
