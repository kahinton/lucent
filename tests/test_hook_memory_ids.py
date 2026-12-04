"""Memory-id vocabulary in hook-injected context.

Both memory-injection hooks must render the full 36-character UUID. The
8-character prefix used previously was the only id vocabulary a model saw
through hook context, and it produced ``get_memory`` calls made of a real
record's first 8 characters plus an invented suffix (8 of 17 failed lookups
in the 2026-10-20 -> 11-03 window). A truncated id cannot be passed back to
any memory tool, so the injected text and metadata carry the full id.
"""

import json
import re

import pytest

from lucent.llm.hooks import HookManager

FULL_ID = "11111111-2222-3333-4444-555555555555"
# An 8-hex-character run that is not part of a longer hex/hyphen run is a
# truncated memory id. The full id's first segment is followed by "-", so it
# never matches.
BARE_PREFIX = re.compile(r"(?<![0-9a-f-])[0-9a-f]{8}(?![0-9a-f-])")


class _MemoryBridge:
    def __init__(self):
        self.calls = []

    async def call_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        memory = {
            "id": FULL_ID,
            "content": "widget cache guard",
            "tags": ["lucent", "widgets"],
        }
        if tool_name == "get_memories":
            return json.dumps({"memories": [memory]})
        return json.dumps(
            {"memories": [dict(memory, similarity_score=0.9)], "total_count": 1}
        )


@pytest.mark.asyncio
async def test_file_memory_hook_renders_full_memory_id():
    manager = HookManager([])
    executions = await manager.before_tool_call(
        tool_name="read_file",
        arguments={"filePath": "/workspace/src/lucent/widgets.py"},
        memory_bridge=_MemoryBridge(),
    )

    text = executions[0].text
    assert FULL_ID in text
    assert not BARE_PREFIX.search(text)
    assert executions[0].metadata["memories"][0]["id"] == FULL_ID


@pytest.mark.asyncio
async def test_message_memory_hook_renders_full_memory_id():
    manager = HookManager(session_state={})
    outcome = await manager.before_model_call(
        messages=[{"role": "user", "content": "what guards the widget cache"}],
        memory_bridge=_MemoryBridge(),
    )

    execution = outcome.injectable_executions[0]
    assert FULL_ID in execution.text
    assert not BARE_PREFIX.search(execution.text)
    assert execution.metadata["memory_ids"] == [FULL_ID]
    assert execution.metadata["memories"][0]["id"] == FULL_ID
