"""Canonical shape of a workflow action.

A workflow action is a free-form dict stored in ``schedules.actions`` (JSONB)
and executed long after it was authored. Each action kind owns a disjoint set
of fields, but nothing in Postgres enforces that split — the only constraint
is "it is an array". This module is the one place that encodes it, so the
authoring surfaces (MCP ``create_workflow``/``update_workflow``) and the
readers (the web UI) cannot drift.

The per-kind requirements come from :mod:`lucent.task_kinds` — the same
registry ``list_task_kinds`` advertises. ``user_interaction`` is an
``action_type`` rather than a task kind, so its shape lives here alone.
"""

from __future__ import annotations

from typing import Any

from lucent.task_kinds import resolve_task_kind

USER_INTERACTION = "user_interaction"
SERVER_FUNCTION = "server_function"

#: Present on every action regardless of kind. ``prompt``/``instructions`` are
#: the authoring aliases folded into ``description`` when it is absent.
COMMON_FIELDS: frozenset[str] = frozenset(
    {
        "action_type",
        "title",
        "description",
        "prompt",
        "instructions",
        "sequence_order",
    }
)

#: The fields each kind owns. Anything outside ``COMMON_FIELDS | KIND_FIELDS``
#: is foreign to the action and is dropped rather than stored.
KIND_FIELDS: dict[str, frozenset[str]] = {
    # list_task_kinds: agent_definition=True, model_class="chat",
    # backend_allowed=True, output_contract_allowed=True, sandbox="optional",
    # config_field="execution_config" (optional placement hint).
    "agent": frozenset(
        {
            "agent_type",
            "agent_definition_id",
            "model",
            "reasoning_effort",
            "backend_id",
            "remote_target_id",
            "execution_config",
            "sandbox_template_id",
            "sandbox_config",
            "output_contract",
            "output_schema",
        }
    ),
    # config_field="execution_config" (required), sandbox="required",
    # agent_definition=False, model_class=None, backend_allowed=False,
    # output_contract_allowed=True.
    "script": frozenset(
        {
            "task_kind",
            "execution_config",
            "sandbox_template_id",
            "sandbox_config",
            "output_contract",
            "output_schema",
        }
    ),
    # config_field="decision_config" (required), agent_type const
    # "decision-step", sandbox="forbidden", backend_allowed=False,
    # output_contract_allowed=False. execution_config is the generic form the
    # task surfaces mirror onto decision_config.
    "decision": frozenset(
        {
            "task_kind",
            "agent_type",
            "agent_definition_id",
            "model",
            "reasoning_effort",
            "execution_config",
            "decision_config",
        }
    ),
    # config_field="fusion_config" (required), sandbox="forbidden",
    # backend_allowed=True, output_contract_allowed=True.
    "fusion": frozenset(
        {
            "task_kind",
            "agent_type",
            "agent_definition_id",
            "model",
            "reasoning_effort",
            "backend_id",
            "execution_config",
            "fusion_config",
            "output_contract",
            "output_schema",
        }
    ),
    # Not a task kind: an action_type. It carries no task-execution fields.
    USER_INTERACTION: frozenset(
        {
            "interaction_type",
            "requires_response",
            "response_prompt",
            "dedupe_key",
            "references",
            "metadata",
            "body",
            "include_trigger_context",
        }
    ),
}

#: Fields a kind cannot run without. Checked only in strict (writer) mode so
#: a legacy row still renders: the writer names what the author must supply,
#: the reader never turns a stored row into a 500.
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "agent": ("agent_type",),
    "script": ("task_kind", "execution_config", "sandbox_template_id"),
    USER_INTERACTION: ("interaction_type",),
}

#: Kinds whose config is required but accepted under more than one name. The
#: catalog names the legacy field; the task surfaces also accept the generic
#: ``execution_config`` and mirror it. Either satisfies the requirement.
REQUIRED_CONFIG: dict[str, tuple[str, ...]] = {
    "decision": ("decision_config", "execution_config"),
    "fusion": ("fusion_config", "execution_config"),
}


def normalize_workflow_action(
    action: dict[str, Any],
    *,
    index: int | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Return ``action`` reshaped to exactly the fields its kind owns.

    * Fold the authoring aliases (``type``, ``instructions``, ``prompt``).
    * Drop keys foreign to the resolved kind — the kind is resolved with the
      same legacy inference every executor uses.
    * Drop ``None`` values for optional fields; a required field left null is
      an error in strict mode and survives untouched otherwise.
    * Required keys are never silently deleted. In strict mode (create/update)
      a missing one raises ``ValueError`` naming the kind and the field.

    Allowed values are copied through untouched, so
    ``execution_config.script`` is byte-for-byte identical. The function is
    idempotent: normalizing a normalized action returns it unchanged.
    """
    if not isinstance(action, dict):
        raise ValueError("A workflow action must be an object")

    action = dict(action)
    if "action_type" not in action and "type" in action:
        action["action_type"] = action.pop("type")
    if "description" not in action:
        if "instructions" in action:
            action["description"] = action.pop("instructions")
        elif "prompt" in action:
            action["description"] = action.pop("prompt")
    action.setdefault("action_type", "task")
    if index is not None:
        action.setdefault("sequence_order", index)

    action_type = action.get("action_type") or "task"
    # Built-in server functions are authored only by the catalog; they are not
    # a task kind and have their own reserved field set.
    if action_type == SERVER_FUNCTION:
        return action

    if action_type == USER_INTERACTION:
        kind = USER_INTERACTION
    else:
        kind = resolve_task_kind(
            kind=action.get("task_kind"),
            agent_type=action.get("agent_type"),
            decision_config=action.get("decision_config"),
            fusion_config=action.get("fusion_config"),
        )

    allowed = COMMON_FIELDS | KIND_FIELDS[kind]
    normalized = {key: value for key, value in action.items() if key in allowed}

    required = set(REQUIRED_FIELDS.get(kind, ()))
    config_names = REQUIRED_CONFIG.get(kind)
    if config_names:
        # The first non-null config name is the one that satisfies the kind and
        # therefore must not be dropped.
        satisfied = next(
            (name for name in config_names if normalized.get(name) is not None),
            None,
        )
        if satisfied is not None:
            required.add(satisfied)

    for key in list(normalized):
        if key not in required and normalized[key] is None:
            del normalized[key]

    if strict:
        missing = [name for name in REQUIRED_FIELDS.get(kind, ()) if normalized.get(name) is None]
        if config_names and not any(normalized.get(name) is not None for name in config_names):
            missing.append(config_names[0])
        if missing:
            title = normalized.get("title") or (f"#{index}" if index is not None else "untitled")
            fields = ", ".join(f"'{name}'" for name in missing)
            raise ValueError(
                f"Workflow action '{title}' (kind '{kind}') is missing required field(s): {fields}"
            )

    return normalized
