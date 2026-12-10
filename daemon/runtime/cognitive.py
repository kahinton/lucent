"""Top-level cognitive-cycle orchestration."""

from __future__ import annotations

import contextlib
import json


class CognitiveCycleMixin:
    """Runs executive planning cycles while leaving lifecycle concerns outside."""

    async def run_cognitive_cycle(self):
        """Run one executive planning cycle without dispatching tasks."""
        from daemon.runtime.has_work_gate import evaluate_org_gate
        from daemon.runtime.module_proxy import runtime

        gate = await evaluate_org_gate(
            org_id=await self._get_daemon_org_id(),
            builtin_key="cognitive_planning",
        )
        if not gate.allows_session:
            runtime.log(
                json.dumps(gate.skip_payload(session="cognitive"), sort_keys=True)
            )
            return

        await self._reload_runtime_settings()
        self.cycle_count += 1
        runtime.log(
            f"=== Cognitive cycle #{self.cycle_count} "
            f"(instance: {self.instance_id}) ==="
        )
        if self._tracer:
            self._cognitive_cycles_total.add(1)
        span = (
            self._tracer.start_as_current_span(
                "daemon.cognitive_cycle",
                attributes={
                    "daemon.cycle_count": self.cycle_count,
                    "daemon.instance_id": self.instance_id,
                },
            )
            if self._tracer
            else contextlib.nullcontext()
        )
        with span:
            if not await runtime._verify_and_provision_key(self.instance_id):
                runtime.log(
                    "Cannot proceed without valid API key — skipping cycle", "ERROR"
                )
                return
            if self.cycle_count == 1:
                await self._check_environment_adaptation()
            prompt = await runtime.build_cognitive_prompt()
            result = await self.run_session(
                f"cognitive-{self.cycle_count}",
                prompt,
                (
                    "Begin your cognitive cycle. Load state, perceive, reason, decide. "
                    "Use memory tools to create tasks and update state. Output a brief "
                    "summary of your decisions."
                ),
            )
            if result:
                runtime.log(
                    f"Cognitive cycle #{self.cycle_count} produced output", "INFO"
                )
