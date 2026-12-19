"""Build one chat turn from data, not from an HTTP request.

A turn used to exist only inside ``chat_stream_v2``: the agent's composed system
prompt, its capability chain, the MCP config, the replay context and the
provider-resume decision were all assembled inline while a browser request was
open. That made the *request* the only thing that could start a turn, so a
background completion had no way to continue a conversation.

Both entry points now build their turn here:

* an HTTP message from ``chat_stream_v2``, and
* a queued inbox row the executor drains when background work settles.

One builder means one behaviour. The only differences are who is speaking
(``TurnInput.kind``) and whether a browser is attached.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from lucent.logging import get_logger

logger = get_logger("chat.turn_builder")


class TurnBuildError(Exception):
    """A turn could not be built for a reason the caller should surface."""

    def __init__(self, status_code: int, detail: str, code: str | None = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code


@dataclass(slots=True)
class TurnInput:
    """Who is speaking, and under what permission mode.

    ``kind='system'`` marks an observation from the world (a request settled, a
    task failed) rather than an instruction from the person. It is persisted as
    a ``user``-role message carrying ``metadata.kind='system_event'`` so replay
    keeps it, while the model is told plainly that it is an event, not a request
    from the person.
    """

    content: str
    kind: str = "user"
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    inbox_id: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    #: Compact provenance rendered with a background event (headline, report
    #: kind, originating request/task). Only meaningful when ``kind='system'``;
    #: it never reaches the model, and never carries agent-facing guidance.
    system_event: dict[str, Any] = field(default_factory=dict)

    @property
    def is_system_event(self) -> bool:
        return self.kind == "system"


@dataclass(slots=True)
class TurnBuildResult:
    """A submit-ready turn plus what the caller needs to report to the UI."""

    spec: Any
    session: Any
    selected_model: str
    engine: Any
    tool_approval_mode: str
    recorder: "_TurnRecorder"
    auto_choice: Any | None = None
    session_event: dict[str, Any] | None = None
    engine_backend: dict[str, Any] | None = None


class _TurnRecorder:
    """Per-turn persistence callbacks.

    One instance per built turn. The executor calls these; nothing here reaches
    for an HTTP request or a browser channel, which is what lets an unattended
    turn use the identical finalization path as an interactive one.
    """

    def __init__(self) -> None:
        self._state: dict[str, Any] = {}
        self._persisted_turns: set[str] = set()

    def register(self, **state: Any) -> None:
        self._state = state

    async def record_assistant(self, text: str) -> None:
        """Persist this turn's assistant message (idempotent per turn)."""
        from lucent.api.routers.chat import (
            _assistant_turn_metadata,
            _mirror_handoff_assistant_turn,
        )
        from lucent.llm.engine_registry import capabilities_for

        s = self._state
        chat_session = s["chat_session"]
        user = s["user"]
        pool = s["pool"]
        engine = s["engine"]
        if not chat_session.repo or not chat_session.session_id or not text:
            return
        turn_id = chat_session.turn_id
        turn_key = str(turn_id) if turn_id else ""
        if turn_key and turn_key in self._persisted_turns:
            return
        message = await chat_session.repo.add_message(
            chat_session.session_id,
            role="assistant",
            content=text,
            org_id=str(user["organization_id"]),
            user_id=str(user["id"]),
            turn_id=turn_id,
            metadata=_assistant_turn_metadata(
                s["selected_model"],
                engine,
                s.get("auto_choice"),
                tool_approval_mode=s.get("tool_approval_mode"),
            ),
        )
        if turn_key:
            self._persisted_turns.add(turn_key)
        if capabilities_for(engine).resume:
            await chat_session.repo.mark_provider_initialized(
                chat_session.session_id,
                str(user["organization_id"]),
                user_id=str(user["id"]),
                provider_session_id=chat_session.provider_session_id,
            )
        await _mirror_handoff_assistant_turn(
            user=user,
            pool=pool,
            chat_session=chat_session,
            content=text,
            assistant_message_id=str(message["id"]) if message else None,
        )

    async def persist_streamed_fallback(self, text: str) -> None:
        """Persist observed streamed text when the engine returned nothing.

        A turn can stream its whole answer and still return ``None`` (tool-round
        limit, timeout, an error after the model already spoke, cancellation).
        Dropping it there made an answer the person watched arrive vanish on
        reload.
        """
        if not text:
            return
        try:
            await self.record_assistant(text)
        except Exception:
            logger.warning("Could not persist streamed assistant text", exc_info=True)

    async def on_turn_finished(self) -> None:
        from lucent.api.routers.chat import _maybe_capture_session_experience

        s = self._state
        await _maybe_capture_session_experience(
            user=s["user"], chat_session=s["chat_session"]
        )


def _error_payload(exc: BaseException) -> dict[str, Any]:
    """Map a terminal failure to the payload the client renders."""
    from lucent.llm.token_quota import TokenQuotaExceeded

    if isinstance(exc, TokenQuotaExceeded):
        return {
            "type": "error",
            "error": str(exc),
            "code": "token_limit_exceeded",
            "detail": {
                "policy": exc.policy_name,
                "dimension": exc.dimension,
                "limit": exc.limit,
                "used": exc.used,
                "window_seconds": exc.window_seconds,
                "scope_mode": exc.scope_mode,
                "model": exc.model_id,
                "models": list(exc.model_ids),
            },
        }
    return {"type": "error", "error": str(exc)}



async def _mint_autonomous_token(
    pool: Any,
    user: dict[str, Any],
    session_id: str,
    input: "TurnInput",
    *,
    ttl_seconds: int,
) -> str | None:
    """Mint a short-lived bearer token for an unattended turn's MCP connection.

    An interactive turn reuses the person's web-session cookie, so its tools run
    under their identity. An unattended turn has no browser and therefore no
    cookie -- and without *some* credential its tool surface would be empty,
    which is exactly the crippled "report but cannot act" behaviour this queue
    exists to remove. The minted key carries the same identity and the same
    scopes, so an autonomous turn is not more privileged than a person's.

    Returns ``None`` only when minting fails; the turn then runs without tools
    rather than failing outright, and says so.
    """
    from datetime import datetime, timedelta, timezone
    from uuid import UUID, uuid4

    try:
        from lucent.db.api_key import ApiKeyRepository

        # Key names are unique per user and a turn can be attempted more than
        # once (a released queue row is retried, a resume replays a build), so
        # the name must be unique per attempt. Deriving it from the row alone
        # made a retry collide with its own earlier key and silently drop the
        # turn's tool surface.
        name = f"chat-autonomous-{session_id[:8]}-{uuid4().hex[:12]}"
        record, plaintext = await ApiKeyRepository(pool).create(
            UUID(str(user["id"])),
            UUID(str(user["organization_id"])),
            name,
            scopes=["read", "write"],
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        )
        return plaintext
    except Exception:
        logger.warning(
            "Could not mint a credential for an unattended turn; running without tools",
            exc_info=True,
        )
        return None


async def build_turn(
    *,
    user: dict[str, Any],
    pool: Any,
    input: TurnInput,
    session_id: str | None,
    surface: str,
    model: str | None = None,
    reasoning_effort: str | None = None,
    reasoning_effort_explicit: bool = False,
    agent_id: str | None = None,
    page_context: dict[str, Any] | None = None,
    session_token: str | None = None,
    auto_choice: Any | None = None,
) -> TurnBuildResult:
    """Assemble everything a turn needs, then hand back a submit-ready spec.

    Raises :class:`TurnBuildError` when the turn cannot run for a reason the
    caller should surface.
    """
    from lucent.api.routers.chat import (
        _CHAT_APPROVAL_INSTRUCTIONS,
        _CHAT_ASK_USER_INSTRUCTIONS,
        _CHAT_BACKGROUND_EVENT_INSTRUCTIONS,
        _assistant_turn_metadata,
        _auto_chat_model_choice,
        _auto_selection_flag,
        _auto_selection_turn_metadata,
        _build_agent_mcp_config,
        _build_mcp_config,
        _can_user_access_model,
        _chat_session_defaults,
        _chat_session_state,
        _chat_tool_grounding_instructions,
        _history_prompt,
        _load_agent_capabilities,
        _load_default_chat_agent,
        _load_project_chat_context,
        _maybe_capture_session_experience,
        _message_history_for_engine,
        _mirror_handoff_assistant_turn,
        _mirror_handoff_user_turn,
        _prepare_persistent_chat_session,
        _render_active_user_context,
        _render_missing_credentials_notice,
        _render_page_context_sections,
        _render_pending_capabilities_notice,
        _resolve_chat_model,
        _stash_auto_selection_metadata,
        chat_timeout_seconds,
        get_token_limit_service,
    )
    from lucent.llm import get_engine_for_model
    from lucent.llm.engine_registry import capabilities_for
    from lucent.llm.engine_resolution import OrganizationProviderMissing, resolve_engine
    from lucent.llm.token_quota import TokenQuotaExceeded
    from lucent.services.chat_turns import ChatTurnSpec
    from lucent.tool_policy import chat_allowed_tools_for_agent

    # ---- turn inputs the route used to derive from the HTTP body ----
    last_message = input.content if input.content else ""
    attachments = list(input.attachments or [])

    defaults = await _chat_session_defaults(
        user=user, pool=pool, session_id=session_id
    )
    if not model:
        model = defaults.get("model")
    # An explicit value — including an explicit null, which clears a stored
    # preference — is used verbatim. Only an absent value falls back to the
    # conversation's saved default.
    if not reasoning_effort and not reasoning_effort_explicit:
        reasoning_effort = defaults.get("reasoning_effort")
    if not agent_id:
        agent_id = defaults.get("agent_id")

    from lucent.llm import model_auto
    from lucent.llm.tool_approval import normalize_approval_mode
    from lucent.model_registry import validate_model, validate_reasoning_effort

    if auto_choice is None and (
        model_auto.is_auto_model(model) or (not model and _auto_selection_flag(user))
    ):
        auto_choice = await _auto_chat_model_choice(
            user=user, pool=pool, messages=[], session_id=session_id
        )
    if auto_choice is not None:
        selected_model = auto_choice.model_id
    else:
        selected_model = _resolve_chat_model(model)

    tool_approval_mode = normalize_approval_mode(
        input.metadata.get("tool_approval_mode") or defaults.get("tool_approval_mode")
    )

    validation_error = validate_model(selected_model)
    if validation_error:
        raise TurnBuildError(400, validation_error)
    if not await _can_user_access_model(user, pool, selected_model):
        raise TurnBuildError(403, "Model is not available to this user")
    effort_error = validate_reasoning_effort(selected_model, reasoning_effort)
    if effort_error:
        raise TurnBuildError(400, effort_error)

    try:
        quota_service = await get_token_limit_service(pool)
        await quota_service.preflight(
            organization_id=str(user["organization_id"]),
            user_id=str(user["id"]),
            model_id=selected_model,
            prompt=input.content or "",
            reserve=False,
        )
    except TokenQuotaExceeded as quota_error:
        raise TurnBuildError(403, str(quota_error), "token_limit_exceeded") from quota_error

    engine_backend: dict[str, Any] | None = None
    try:
        resolution = await resolve_engine(
            selected_model,
            org_id=str(user["organization_id"]),
            pool=pool,
        )
        engine = resolution.engine
        engine_backend = resolution.backend
        logger.info(
            "Chat engine resolved: %s (source=%s, backend=%s)",
            engine.name,
            resolution.source,
            (resolution.backend or {}).get("name") or "-",
        )
    except OrganizationProviderMissing as provider_error:
        # A tenant with no provider for the model is a configuration conflict,
        # not a transient resolution failure. Falling through to the default
        # engine would run the turn on a provider this organization does not own.
        raise TurnBuildError(409, str(provider_error), "provider_missing") from provider_error
    except Exception:
        engine = get_engine_for_model(selected_model)

    # Build system prompt — load the agent definition (skills, managed tools).
    # When no agent is explicitly selected, fall back to the built-in `lucent`
    # identity so the default chat persona is composed from the same definition
    # the daemon uses (agents are built the same way in chat and the daemon).
    system_prompt_parts = []
    agent_name = None
    agent_skill_names: list[str] = []
    agent_managed_tools: list[dict[str, Any]] = []
    agent_hooks: list[dict[str, Any]] = []
    agent_mcp_servers: list[dict[str, Any]] = []
    # The agent actually composed for this turn (may be the lucent default even
    # when the user did not pick one). Used for hooks, managed-tool grants, and
    # tool allow-listing so the default persona has full parity.
    effective_agent_id = agent_id

    try:
        from lucent.db.definitions import DefinitionRepository
        from lucent.llm.agent_composition import (
            render_managed_tools_section,
            render_skills_section,
        )

        agent = None
        from lucent.db.definitions import get_authorized_definitions_pool

        agent_pool = await get_authorized_definitions_pool(
            pool, {"id": str(user["id"]), "organization_id": str(user["organization_id"])}
        )
        if agent_id:
            # Usage is clearance-driven and default-deny: the picked agent must
            # be granted to this principal, exactly like the picker's listing.
            agent = await DefinitionRepository(agent_pool).get_usable_agent(agent_id)
            if not agent:
                raise TurnBuildError(403, "Agent is not available to this user")
        else:
            # Default persona: resolved through the same clearance gate as a
            # picked agent, so withdrawing the built-in's org grant narrows it.
            agent = await _load_default_chat_agent(
                pool, user, str(user["organization_id"])
            )
        if agent:
            effective_agent_id = str(agent["id"])
            system_prompt_parts.append(agent.get("content", ""))
            agent_name = agent.get("name", "Lucent")
            # The agent is the structural hub: capabilities reach this turn only
            # when this user can read them AND has consented (or is exempt).
            capabilities = await _load_agent_capabilities(
                pool, user, effective_agent_id, str(user["organization_id"])
            )
            # Skills are listed (name/id/description); the agent loads full
            # instructions on demand via get_skill_definition.
            skills = capabilities.skills
            agent_skill_names = capabilities.skill_names
            skills_section = render_skills_section(skills)
            if skills_section:
                system_prompt_parts.append(skills_section)
            agent_managed_tools = capabilities.managed_tools
            tools_section = render_managed_tools_section(agent_managed_tools)
            if tools_section:
                system_prompt_parts.append(tools_section)
            if capabilities.pending:
                # Tell the model what it is missing so it can point the user at
                # the approvals panel instead of guessing or failing silently.
                system_prompt_parts.append(
                    _render_pending_capabilities_notice(capabilities.pending)
                )
            # Hooks and MCP servers come from the same resolution, so they are
            # filtered identically. Loading them separately is what previously
            # let an unfiltered read bypass the capability gates.
            agent_hooks = capabilities.hooks
            agent_mcp_servers = capabilities.mcp_servers
    except Exception:
        logger.debug("Failed to load agent definition for chat", exc_info=True)

    if not system_prompt_parts:
        # Default Lucent system prompt
        display_name = user.get("display_name", "a user")
        system_prompt_parts.append(
            "You are Lucent, an AI assistant embedded in the Lucent Memory System.\n"
            f"You're talking with {display_name}.\n"
            "Be helpful, concise, and knowledgeable. "
            "You have access to MCP tools for memory search, creation, and management.\n"
            f"{_chat_tool_grounding_instructions()}\n"
            "Format responses in markdown when helpful.\n"
            f"Current time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}."
        )

    if agent_id and agent_name:
        system_prompt_parts.append(_chat_tool_grounding_instructions())
        if agent_name == "definition-engineer":
            system_prompt_parts.append(
                "## Web Agent Composer context\n"
                "You are running inside the Agent Composer web page, helping a human "
                "create agents, skills, and managed tools conversationally. There is no "
                "daemon task_id "
                "in this session, so do not call or ask for `log_task_event`. When the "
                "user wants a new capability, ask concise clarifying questions only when "
                "needed, then use `create_skill_definition`, `create_tool_definition`, "
                "and `create_agent_definition` to create proposed definitions. For requests "
                "like 'connect to an API and do X', prefer proposing a managed tool with a "
                "tight JSON input schema, explicit credential references, no-network or "
                "allowlist network policy, and small resource limits. Do not approve, run, "
                "or grant definitions from "
                "chat; tell the user to review proposals in the Pending tab. Keep language "
                "plain and avoid assuming the user knows prompt-engineering terminology.\n"
                "Lucent supports three lightweight agent kinds inside the existing definition "
                "framework: `functional` agents primarily perform a job or workflow; `persona` "
                "agents primarily provide a consistent stance, voice, relationship, or judgment "
                "style; `hybrid` agents combine both. Persona agents are still real agent "
                "definitions: give them clear boundaries, escalation rules, and any skills/tools "
                "they need. When creating an agent, include `proposal_evidence` with "
                "at least `agent_kind` (`functional`, `persona`, or `hybrid`) and "
                "a short `agent_kind_reason`."
            )
        elif agent_name == "workflow-composer":
            system_prompt_parts.append(
                "## Web Workflow Wizard context\n"
                "You are running inside the Workflow Wizard web page, helping a human "
                "turn an automation idea into a Lucent workflow. There is no daemon "
                "task_id in this session, so do not call or ask for `log_task_event`. "
                "Use `list_workflows` to avoid duplicates, `list_available_models` only "
                "when model choice matters, and `list_agent_definitions(status=\"active\")` "
                "before naming action agents. Use `create_workflow` only after the user "
                "explicitly asks you to create the workflow or confirms your draft. Never "
                "invent agent types such as `general-purpose`; if an agent name is not in "
                "the active-agent list, do not include it in the draft or create call. "
                "Prefer drafting trigger, request template, ordered actions, and review "
                "criteria before creating. For actions, use `task` when work should run "
                "through the daemon queue, and `user_interaction` when the workflow's "
                "output should be a Handoff message or clarification for the "
                "user. Keep explanations plain-language and reflect "
                "the UI model: schedule/manual/webhook/integration-event trigger, "
                "request, actions, Handoffs, outputs, review. Do not invent server_function "
                "actions; those are source-defined built-in maintenance workflows. For "
                "automated System One checks between steps, use a `task` action with "
                "agent_type `decision-step` and a `decision_config` carrying named "
                "noul/choice/score questions judged against the state built from the "
                "prior step results; an optional `threshold_policy` fails the step, "
                "stops the flow, or sends it to review when a score falls below its "
                "min. Never put a "
                "decision-class model in a normal step's `model` field — it is a "
                "decision step (or nothing) for decision models."
            )

    system_prompt_parts.append(await _render_active_user_context(user, pool))
    # Interaction guidance is unconditional: every chat surface can ask a
    # question, and an agent definition that never learned the tool would
    # otherwise fall back to asking in prose.
    system_prompt_parts.append(_CHAT_ASK_USER_INSTRUCTIONS)
    if tool_approval_mode == "ask":
        system_prompt_parts.append(_CHAT_APPROVAL_INSTRUCTIONS)
    if input.is_system_event:
        system_prompt_parts.append(_CHAT_BACKGROUND_EVENT_INSTRUCTIONS)
    # Page awareness is shared with the (retired) v1 composer path via the same
    # helper, so an embedded surface cannot silently lose grounding.
    system_prompt_parts.extend(
        await _render_page_context_sections(user, pool, page_context)
    )
    system_prompt = "\n\n".join(system_prompt_parts)
    # Hooks were resolved with the rest of the capability chain above; an agent
    # whose hook the user never consented to runs without it.

    last_message = input.content
    attachments = input.attachments
    chat_session = await _prepare_persistent_chat_session(
        user=user,
        pool=pool,
        session_id=session_id,
        kind=surface,
        engine_name=engine.name,
        model=selected_model,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        last_message=last_message,
        attachments=attachments,
        input_kind=input.kind,
        system_event=input.system_event,
    )
    # Delegated work belongs in the model's own context: the conversation is the
    # supervisor of every request it created, so it must never answer "I have no
    # way to know" about work it started. Loaded after the session resolves so the
    # digest covers requests created earlier in this same session.
    if chat_session.session_id:
        try:
            from lucent.services.delegated_work import (
                build_delegated_work_digest_for_session,
            )

            digest = await build_delegated_work_digest_for_session(
                pool,
                session_id=chat_session.session_id,
                org_id=str(user["organization_id"]),
            )
            if digest:
                system_prompt = f"{system_prompt}\n\n{digest}"
        except Exception:
            logger.debug("Could not build delegated-work digest", exc_info=True)
    if auto_choice is not None:
        await _stash_auto_selection_metadata(
            chat_session=chat_session,
            choice=auto_choice,
            org_id=str(user["organization_id"]),
        )
    await _mirror_handoff_user_turn(
        user=user,
        pool=pool,
        chat_session=chat_session,
        content=last_message,
    )
    fallback_history = []
    persisted_history = chat_session.previous_messages or fallback_history
    resume_provider = bool(
        capabilities_for(engine).resume
        and chat_session.provider_session_id
        and chat_session.provider_initialized
    )
    # Engines without provider-native resume replay the conversation as
    # ``message_history`` — a turn-by-turn message list. Flattening the same
    # history into ``prompt`` as well would send every prior turn twice,
    # doubling the context the provider bills and the context bar reports, so
    # the prompt for those engines is only this turn's text.
    replay_history = not capabilities_for(engine).resume and bool(
        chat_session.previous_messages
    )
    if replay_history:
        prompt = last_message
        message_history = _message_history_for_engine(chat_session.previous_messages)
    else:
        # A resumed provider session already holds the conversation; anything
        # else (an engine with no history to replay, e.g. an ephemeral session)
        # still needs the transcript in the prompt itself.
        prompt = last_message if resume_provider else _history_prompt(
            persisted_history, last_message
        )
        message_history = None

    # An unattended run has no browser cookie; it mints a short-lived key so its
    # MCP connection is authenticated as the same person, with the same tool surface.
    if session_token is None and session_id:
        session_token = await _mint_autonomous_token(
            pool, user, session_id, input, ttl_seconds=chat_timeout_seconds() + 900
        )
    allowed_tools = chat_allowed_tools_for_agent(agent_name, agent_skill_names)
    ordinary_managed_tools = [
        tool for tool in agent_managed_tools
        if not (tool.get("runtime_config") or {}).get("mcp_proxy")
    ]
    if ordinary_managed_tools:
        for tool in ("list_tool_definitions", "get_tool_definition", "run_managed_tool"):
            if tool not in allowed_tools:
                allowed_tools.append(tool)
    # Projects: load the chat's project context (fail-closed repo read) so the
    # engine can render the project's standing block into the system prompt
    # this turn. Unfiled chats get None and everything no-ops.
    project_chat_context = await _load_project_chat_context(
        user, pool, chat_session.session_id
    )
    mcp_config = (
        _build_mcp_config(
            session_token,
            llm_session_id=chat_session.session_id,
            llm_turn_id=chat_session.turn_id,
            llm_message_id=chat_session.user_message_id,
            agent_definition_id=effective_agent_id,
            tools=allowed_tools,
            tool_approval_mode=tool_approval_mode,
        )
        if session_token
        else {}
    )
    if any((tool.get("runtime_config") or {}).get("mcp_proxy") for tool in agent_managed_tools):
        mcp_config["memory-server"]["exclude_tools"] = ["run_managed_tool"]
    # MCP servers were resolved with the rest of the capability chain; the
    # unfiltered junction read is no longer performed here.
    (
        agent_mcp_config,
        enable_agent_provider_discovery,
        missing_mcp_credentials,
    ) = await _build_agent_mcp_config(agent_mcp_servers)
    mcp_config.update(agent_mcp_config)
    if missing_mcp_credentials:
        # A connector whose credential this user has not added is skipped from the
        # tool surface, but the model must know why so it can tell the user to add
        # the secret rather than reporting a capability gap.
        notice = _render_missing_credentials_notice(missing_mcp_credentials)
        if notice:
            system_prompt_parts.append(notice)
            logger.info(
                "Chat v2: %d connector(s) need this user's credentials: %s",
                len(missing_mcp_credentials),
                ", ".join(sorted(missing_mcp_credentials)),
            )

    logger.info(
        "Chat v2 session: engine=%s, model=%s, agent=%s",
        engine.name,
        selected_model,
        agent_name or "default",
    )

    # ------------------------------------------------------------------
    # Execution ownership moved to the server-side turn executor
    # (lucent.services.chat_turns). This handler authenticates and prepares
    # the turn; the executor owns the asyncio task, the durable llm_turns
    # ledger row, the per-turn event log and the subscriber fan-out. A socket
    # close DETACHES this viewer and leaves the turn running — only the
    # explicit cancel route stops it.
    # ------------------------------------------------------------------
    if tool_approval_mode == "ask" and not chat_session.session_id:
        # An ephemeral chat has no conversation to address, so it keeps auto
        # behavior rather than denying every tool (unchanged).
        logger.info("Chat v2: tool approval downgraded to auto (no persistent session)")
        tool_approval_mode = "auto"

    engine_approval = None
    if tool_approval_mode == "ask":
        from lucent.llm.tool_approval import EngineApproval
        from lucent.settings import chat_tool_approval_timeout_seconds

        engine_approval = EngineApproval(
            mode="ask",
            session_id=chat_session.session_id,
            timeout_seconds=chat_tool_approval_timeout_seconds(
                organization_id=str(user["organization_id"])
            ),
        )

    persisted_assistant_turns: set[str] = set()

    async def _record_assistant_turn(text: str) -> None:
        """Persist this turn's assistant message (idempotent per turn).

        Unchanged code path: message ordering, session title/status updates
        (via add_message), provider-session marking and Handoff mirroring all
        behave exactly as they did before the turn was lifted out of the
        response generator.
        """
        if not chat_session.repo or not chat_session.session_id or not text:
            return
        turn_id = chat_session.turn_id
        turn_key = str(turn_id) if turn_id else ""
        if turn_key and turn_key in persisted_assistant_turns:
            return
        message = await chat_session.repo.add_message(
            chat_session.session_id,
            role="assistant",
            content=text,
            org_id=str(user["organization_id"]),
            user_id=str(user["id"]),
            turn_id=turn_id,
            metadata=_assistant_turn_metadata(
                selected_model,
                engine,
                auto_choice,
                tool_approval_mode=tool_approval_mode,
            ),
        )
        if turn_key:
            persisted_assistant_turns.add(turn_key)
        if capabilities_for(engine).resume:
            await chat_session.repo.mark_provider_initialized(
                chat_session.session_id,
                str(user["organization_id"]),
                user_id=str(user["id"]),
                provider_session_id=chat_session.provider_session_id,
            )
        # Keep the owning Handoff thread one conversation, not one side of it.
        await _mirror_handoff_assistant_turn(
            user=user,
            pool=pool,
            chat_session=chat_session,
            content=text,
            assistant_message_id=str(message["id"]) if message else None,
        )

    async def _persist_streamed_fallback(text: str) -> None:
        """Persist observed streamed text when the engine returned nothing.

        The executor passes the text it accumulated from the event stream. A
        turn can stream its whole answer and still return None (tool-round
        limit, idle/hard timeout, an engine error after the model already
        spoke, a cancellation); dropping it there meant the person watched an
        answer arrive and then saw it vanish on reload. ``_record_assistant_turn``
        is idempotent per turn, so a real result already persisted wins.
        """
        if not text:
            return
        try:
            await _record_assistant_turn(text)
        except Exception:
            logger.warning(
                "Chat v2: could not persist streamed assistant text",
                exc_info=True,
            )

    async def _on_turn_finished() -> None:
        await _maybe_capture_session_experience(user=user, chat_session=chat_session)

    def _error_payload(exc: BaseException) -> dict[str, Any]:
        """Map a terminal failure to the SSE payload the client renders."""
        if isinstance(exc, TokenQuotaExceeded):
            # Expected, actionable outcome: its own code so the client renders
            # guidance rather than a crash.
            return {
                "type": "error",
                "error": str(exc),
                "code": "token_limit_exceeded",
                "detail": {
                    "policy": exc.policy_name,
                    "dimension": exc.dimension,
                    "limit": exc.limit,
                    "used": exc.used,
                    "window_seconds": exc.window_seconds,
                    "scope_mode": exc.scope_mode,
                    # ``model`` stays a single string for existing consumers;
                    # ``models`` carries the full policy scope.
                    "model": exc.model_id,
                    "models": list(exc.model_ids),
                },
            }
        return {"type": "error", "error": str(exc)}

    # Thread the raw latest user text for the message-memory-lookup hook
    # (living-memory M3): the prompt can still be the flattened transcript
    # (_history_prompt) for engines that have no history to replay, so the
    # hook must not re-derive the turn's topic from it. The hook falls back to
    # prompt-derived extraction when the key is absent.
    session_state_for_engine = (
        _chat_session_state(chat_session.session_id)
        if capabilities_for(engine).hooks
        else None
    )
    if session_state_for_engine is not None:
        session_state_for_engine["_latest_user_text"] = last_message
        # Projects: the engine renders the project block into the system
        # prompt from this fail-closed-loaded snapshot (re-read every turn).
        if project_chat_context:
            session_state_for_engine["_project_context"] = project_chat_context
        else:
            session_state_for_engine.pop("_project_context", None)


    recorder = _TurnRecorder()

    spec = ChatTurnSpec(
        turn_id=chat_session.turn_id,
        session=chat_session,
        user=user,
        pool=pool,
        engine=engine,
        model=selected_model,
        reasoning_effort=reasoning_effort,
        system_prompt=system_prompt,
        prompt=prompt,
        mcp_config=mcp_config,
        timeout=chat_timeout_seconds(),
        idle_timeout=chat_timeout_seconds(),
        provider_session_id=chat_session.provider_session_id,
        resume=resume_provider,
        message_history=message_history,
        hooks=agent_hooks,
        session_state=session_state_for_engine,
        current_user_text=last_message,
        attachments=attachments,
        managed_tools=(
            agent_managed_tools if capabilities_for(engine).managed_tools else None
        ),
        audit_context={
            "source": input.source or "chat.stream_v2",
            "organization_id": str(user["organization_id"]),
            "user_id": str(user["id"]),
            "session_id": chat_session.session_id,
            "turn_id": chat_session.turn_id,
            "message_id": chat_session.user_message_id,
            "model": selected_model,
            "reasoning_effort": reasoning_effort,
            "engine": engine.name,
            "agent_definition_id": effective_agent_id,
            "skill_names": agent_skill_names,
            "user_role": str(user.get("role") or ""),
            **({"engine_backend": engine_backend} if engine_backend else {}),
        },
        enable_config_discovery=enable_agent_provider_discovery,
        approval=engine_approval,
        record_assistant=recorder.record_assistant,
        persist_partial=recorder.persist_streamed_fallback,
        on_turn_finished=recorder.on_turn_finished,
        error_payload=_error_payload,
        request={
            "kind": "chat_turn",
            "last_message": last_message,
            "model": selected_model,
            "reasoning_effort": reasoning_effort,
            "agent_id": agent_id,
            "effective_agent_id": effective_agent_id,
            "surface": surface,
            "tool_approval_mode": tool_approval_mode,
            "session_id": chat_session.session_id,
            "user_message_id": chat_session.user_message_id,
            "attachment_count": len(attachments),
        },
        inbox_id=input.inbox_id,
    )
    recorder.register(
        chat_session=chat_session,
        user=user,
        pool=pool,
        engine=engine,
        selected_model=selected_model,
        auto_choice=auto_choice,
        tool_approval_mode=tool_approval_mode,
    )

    session_event = None
    if chat_session.session_id:
        session_event = {
            "type": "session",
            "session_id": chat_session.session_id,
            "user_message_id": chat_session.user_message_id,
            "turn_id": chat_session.turn_id,
        }
        if auto_choice is not None:
            session_event["model_selected"] = _auto_selection_turn_metadata(auto_choice)

    return TurnBuildResult(
        spec=spec,
        session=chat_session,
        selected_model=selected_model,
        engine=engine,
        tool_approval_mode=tool_approval_mode,
        auto_choice=auto_choice,
        session_event=session_event,
        recorder=recorder,
        engine_backend=engine_backend,
    )
