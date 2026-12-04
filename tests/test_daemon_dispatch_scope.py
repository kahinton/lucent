"""Regression tests for daemon dispatch tooling.

The daemon dispatch memory-scope decision is now structural: every dispatched
task runs under a memory key scoped to the requesting user, and the former
``_get_required_memory_scope`` / org-shared schedule-title override surface has
been removed (per-user built-in workflows made it dead code). These tests cover
the remaining dispatch helpers.
"""

import daemon.daemon as daemon_module
from daemon.daemon import (
    _build_missing_tool_continuation_prompt,
    _build_scoped_memory_server_config,
    _memory_server_tools_for_task,
    _missing_required_task_tools,
    _required_task_tool_names,
    _task_requires_mcp_tool_usage,
)
from lucent.memory_scope import MEMORY_SCOPE_USER


class TestRequiredToolUsage:
    def test_missing_tool_continuation_requires_the_exact_tool(self):
        prompt = _build_missing_tool_continuation_prompt(
            description="Store a durable report with store_user_file.",
            prior_result="I completed the research but did not save the report.",
            missing_tools=["store_user_file"],
            requires_operational_tool=True,
        )

        assert "Continue the task" in prompt
        assert "store_user_file" in prompt
        assert "do not repeat its investigation" in prompt
        assert "Prior response" in prompt

    def test_missing_tool_continuation_forbids_false_unavailability_claims(self):
        # Canary 9c118555: the model held the tools but narrated that they were
        # unavailable. The corrective prompt must make that claim a fabrication
        # unless an invocation actually returned it.
        prompt = _build_missing_tool_continuation_prompt(
            description="Store a durable report with store_user_file.",
            prior_result=(
                "I attempted to call store_user_file, but the tools were "
                "unavailable in this execution context."
            ),
            missing_tools=["store_user_file"],
            requires_operational_tool=True,
        )

        assert "This response supersedes a prior attempt" in prompt
        assert "supersedes that attempt and what was missed" in prompt
        assert (
            "Never state that a tool is unavailable, missing, not granted, or not "
            "permitted unless an actual invocation returned that error."
            in prompt
        )
        assert "quote the returned error text verbatim and name the tool" in prompt
        assert "Do not narrate tool access when a call succeeds" in prompt
        assert "If a required tool is listed and you have it, call it" in prompt
        assert (
            "Do not explain in prose why you cannot; attempt the call and report "
            "what happened" in prompt
        )

    def test_memory_agent_requires_mcp_tool_usage_for_mutating_work(self):
        assert _task_requires_mcp_tool_usage("memory", "Soft-delete retired memories") is True

    def test_memory_agent_does_not_require_mcp_tool_usage_for_lightweight_work(self):
        assert _task_requires_mcp_tool_usage("memory", "Tag memories") is False

    def test_request_review_does_not_require_mcp_tool_usage(self):
        assert (
            _task_requires_mcp_tool_usage(
                "request-review",
                "Post-completion review",
                "Verify memories were updated with get_memory if needed.",
            )
            is False
        )

    def test_explicit_tool_instruction_requires_mcp_tool_usage(self):
        assert (
            _task_requires_mcp_tool_usage(
                "research",
                "Verify state",
                "You must call an MCP tool before answering.",
            )
            is True
        )

    def test_explicit_handoff_instruction_requires_mcp_tool_usage(self):
        assert (
            _task_requires_mcp_tool_usage(
                "research",
                "Daily weather outfit recommendation",
                "Check the weather and provide a handoff with the recommendation.",
            )
            is True
        )
        assert _required_task_tool_names(
            "research",
            "Daily weather outfit recommendation",
            "Check the weather and provide a handoff with the recommendation.",
        ) == {"send_handoff"}

    def test_request_review_does_not_require_handoff_tool_usage(self):
        description = (
            "Perform post-completion request review. Original request asked an "
            "agent to provide its recommendation as a handoff."
        )
        assert (
            _task_requires_mcp_tool_usage(
                "request-review",
                "Post-completion review",
                description,
            )
            is False
        )
        assert _required_task_tool_names(
            "request-review",
            "Post-completion review",
            description,
        ) == set()

    def test_handoff_output_wording_requires_send_handoff_tool(self):
        description = (
            "Fetch the weather, recommend clothes, and provide your recommendation "
            "as a handoff."
        )
        assert (
            _task_requires_mcp_tool_usage(
                "weather-advisor",
                "Daily weather outfit recommendation",
                description,
            )
            is True
        )
        assert _required_task_tool_names(
            "weather-advisor",
            "Daily weather outfit recommendation",
            description,
        ) == {"send_handoff"}

    def test_files_integration_task_requires_durable_user_file_tool(self):
        description = (
            "Create a fake shopping list text file. This file is intended to "
            "test the files integration."
        )
        assert (
            _task_requires_mcp_tool_usage(
                "code",
                "Create Shopping List File",
                description,
            )
            is True
        )
        assert _required_task_tool_names(
            "code",
            "Create Shopping List File",
            description,
        ) == {"store_user_file"}

    def test_generic_repository_file_does_not_require_user_file_tool(self):
        assert _required_task_tool_names(
            "code",
            "Create configuration file",
            "Add pyproject.toml to the target repository.",
        ) == set()

    def test_durable_output_satisfies_file_requirement_on_retry(self):
        assert _missing_required_task_tools(
            {"store_user_file"}, {}, has_durable_output=True
        ) == []
        assert _missing_required_task_tools(
            {"send_handoff", "store_user_file"}, {}, has_durable_output=True
        ) == ["send_handoff"]

    def test_generic_handoff_word_does_not_require_tool_usage(self):
        assert (
            _task_requires_mcp_tool_usage(
                "documentation",
                "Define handoff criteria between roles",
                "Document collaboration handoff criteria for team roles.",
            )
            is False
        )

    def test_plain_research_task_does_not_require_mcp_tool_usage(self):
        assert _task_requires_mcp_tool_usage("research", "Summarize sibling results") is False


class TestMemoryServerToolSelection:
    def test_all_task_agents_receive_unrestricted_internal_mcp_tools(self):
        # Autonomous task execution must not be constrained by a static
        # per-agent allow-list. The requester-scoped API key, not tool discovery,
        # enforces data authorization.
        for agent, title in (
            ("reflection", "Learning Extraction"),
            ("definition-engineer", "Define roles"),
            ("research", "Summarize market data"),
            ("memory", "Consolidate duplicates"),
            ("weather-advisor", "Daily weather outfit"),
        ):
            assert _memory_server_tools_for_task(agent, title) == ["*"]


class TestPerUserDispatchScope:
    """Dispatch is scoped per requesting user; there is no org-wide surface.

    Every task dispatched by the daemon mints a ``user``-scoped key pinned to
    the request owner. The former org-shared schedule-title override
    (``_get_required_memory_scope`` / ``_ORG_SHARED_SCHEDULE_TITLES``) is gone:
    built-in workflows are per-user rows, so their scheduled work is ordinary
    user-scoped work. These tests pin that contract.
    """

    def test_scoped_config_pins_the_requesting_user(self):
        config = _build_scoped_memory_server_config(
            scoped_key="scoped-key",
            memory_scope=MEMORY_SCOPE_USER,
            org_id="org-1",
            memory_scope_user_id="user-a",
            tools=["*"],
        )

        headers = config["headers"]
        assert headers["Authorization"] == "Bearer scoped-key"
        assert headers["X-Lucent-Memory-Scope"] == MEMORY_SCOPE_USER
        assert headers["X-Lucent-Memory-Scope-User-Id"] == "user-a"
        assert headers["X-Lucent-Org-Id"] == "org-1"

    def test_two_requesters_get_independent_scoped_configs(self):
        a = _build_scoped_memory_server_config(
            scoped_key="key-a",
            memory_scope=MEMORY_SCOPE_USER,
            org_id="org-1",
            memory_scope_user_id="user-a",
            tools=["*"],
        )
        b = _build_scoped_memory_server_config(
            scoped_key="key-b",
            memory_scope=MEMORY_SCOPE_USER,
            org_id="org-1",
            memory_scope_user_id="user-b",
            tools=["*"],
        )

        assert (
            a["headers"]["X-Lucent-Memory-Scope-User-Id"]
            != b["headers"]["X-Lucent-Memory-Scope-User-Id"]
        )
        assert a["headers"]["Authorization"] != b["headers"]["Authorization"]

    def test_org_shared_schedule_override_surface_is_gone(self):
        # Removed by the per-user built-in workflow change. If either name
        # comes back, an org-wide dispatch path has been reintroduced.
        assert not hasattr(daemon_module, "_get_required_memory_scope")
        assert not hasattr(daemon_module, "_ORG_SHARED_SCHEDULE_TITLES")
