"""Tests for the workflow action shape contract.

Each action kind in ``schedules.actions`` owns a disjoint set of fields. These
tests pin the one normalizer every create/update/read surface shares.
"""

import pytest

from lucent.workflow_actions import normalize_workflow_action

SCRIPT_BODY = "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'total': 42}))\n"


def _script_action(**overrides):
    action = {
        "action_type": "task",
        "title": "Compute the report",
        "task_kind": "script",
        "execution_config": {
            "source": "inline",
            "script": SCRIPT_BODY,
            "env": {"MODE": "report"},
        },
        "sandbox_template_id": "tpl-1",
    }
    action.update(overrides)
    return action


def test_script_action_carrying_agent_type_is_normalized_clean():
    normalized = normalize_workflow_action(
        _script_action(agent_type="lucent"), index=0, strict=True
    )

    assert "agent_type" not in normalized
    assert normalized["task_kind"] == "script"


def test_agent_action_carrying_six_nulls_keeps_only_real_fields():
    normalized = normalize_workflow_action(
        {
            "action_type": "task",
            "title": "Summarize the inbox",
            "agent_type": "code",
            "model": "gpt-test",
            "reasoning_effort": None,
            "sandbox_template_id": None,
            "sandbox_config": None,
            "output_contract": None,
            "decision_config": None,
            "fusion_config": None,
            "interaction_type": None,
            "sequence_order": 0,
        },
        index=0,
        strict=True,
    )

    assert normalized == {
        "action_type": "task",
        "title": "Summarize the inbox",
        "agent_type": "code",
        "model": "gpt-test",
        "sequence_order": 0,
    }


def test_script_action_missing_sandbox_template_raises_naming_the_field():
    action = _script_action()
    action.pop("sandbox_template_id")

    with pytest.raises(ValueError) as excinfo:
        normalize_workflow_action(action, index=0, strict=True)

    message = str(excinfo.value)
    assert "script" in message
    assert "sandbox_template_id" in message


def test_normalizing_twice_is_a_noop_the_second_time():
    once = normalize_workflow_action(
        _script_action(agent_type="lucent", description=None),
        index=0,
        strict=True,
    )
    twice = normalize_workflow_action(once, index=0, strict=True)

    assert twice == once


def test_script_body_is_byte_identical_before_and_after():
    action = _script_action()

    normalized = normalize_workflow_action(action, index=0, strict=True)

    assert normalized["execution_config"]["script"] == SCRIPT_BODY
    assert (
        normalized["execution_config"]["script"].encode()
        == action["execution_config"]["script"].encode()
    )
    assert normalized["execution_config"] == action["execution_config"]


def test_user_interaction_drops_task_fields():
    normalized = normalize_workflow_action(
        {
            "action_type": "user_interaction",
            "title": "Ask for approval",
            "interaction_type": "clarification",
            "requires_response": True,
            "agent_type": None,
            "model": None,
            "execution_config": None,
            "sandbox_template_id": None,
            "output_contract": None,
            "decision_config": None,
            "fusion_config": None,
        },
        index=0,
        strict=True,
    )

    assert normalized == {
        "action_type": "user_interaction",
        "title": "Ask for approval",
        "interaction_type": "clarification",
        "requires_response": True,
        "sequence_order": 0,
    }


def test_read_mode_drops_foreign_keys_without_raising():
    """Legacy rows render clean even when a required field is absent."""
    normalized = normalize_workflow_action(
        {
            "action_type": "task",
            "title": "Legacy script",
            "task_kind": "script",
            "agent_type": "lucent",
            "decision_config": None,
        },
        index=3,
    )

    assert "agent_type" not in normalized
    assert "decision_config" not in normalized
    assert normalized["sequence_order"] == 3
