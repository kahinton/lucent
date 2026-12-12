"""Enforce the verbatim-ID contract on every model-facing ID parameter.

The contract: any parameter that carries a UUID must be documented identically
everywhere, so a model is never taught to abbreviate, pad, or reconstruct an id.

Discovery is deliberately dynamic. The real server surface is imported and its
tool schemas introspected, so a NEW ID-taking tool added later — in any tool
module — fails these tests automatically instead of silently escaping a
hardcoded list.

The rule is wrapped at fixed word boundaries to respect the repository's
100-character line limit. The wording is byte-identical at every site; only the
leading indentation differs, so comparisons are made after per-line ``strip()``
and whitespace normalization.
"""

from __future__ import annotations

import re

import pytest

from lucent.llm.memory_injection_gate import _memory_state
from lucent.server import mcp as server_mcp

# One contract, one spelling. Every site must contain these exact lines (their
# leading indentation is the only permitted difference).
ID_RULE_LINES = (
    "IDs are 36-character UUIDs and are always returned in full. Pass the value",
    "verbatim — never abbreviate it to a short prefix, never zero-pad or extend it,",
    "and never rebuild it from memory of a previous turn. If you only have a short",
    "form, re-read the record that owns the id.",
)
ID_VERBATIM_RULE = " ".join(ID_RULE_LINES)

# A parameter that accepts either a UUID or an exact name cannot truthfully say
# "IDs are 36-character UUIDs ..."; it carries the shorter dual-form sentence.
UUID_OR_NAME_RULE = "Pass the UUID verbatim, or the exact name."
UUID_OR_NAME_PARAMETERS = {"tool"}

# A distinctive fragment used to catch paraphrases: the rule carries it exactly
# once, so any other occurrence means a second, non-identical wording exists.
_RULE_FINGERPRINT = "36-character UUIDs"
_RULE_OCCURRENCE_RE = re.compile(r"IDs are 36-character UUIDs.*?owns the id\.", re.S)

# ID-shaped parameter names that are deliberately NOT covered, because the
# value is not a Lucent UUID and asserting the rule would be false.
NON_UUID_ID_PARAMETERS = {
    "external_id": "provider-native identifier (issue number / external system id)",
    "instance_id": "daemon instance label such as 'local', not a UUID",
}


def _normalize(text: str) -> str:
    """Collapse all whitespace so wrapped and unwrapped forms compare equal."""
    return " ".join(text.split())


def _build_registered_tools() -> dict[str, object]:
    """The exact tool surface the server hands to every engine.

    Importing ``lucent.server`` runs every module's real registration, so an
    ID-taking tool added to any module is scanned with no test change.
    """
    return {tool.name: tool for tool in server_mcp._tool_manager.list_tools()}


_REGISTERED_TOOLS = _build_registered_tools()


@pytest.fixture(scope="module")
def registered_tools() -> dict[str, object]:
    return _REGISTERED_TOOLS


def _id_parameters(tool: object) -> list[str]:
    """ID-bearing parameters of a registered tool.

    Names ending in ``_id``/``_ids`` are IDs by convention; ``tool`` is the one
    parameter that also accepts a definition name. Provider/instance identifiers
    are excluded in ``NON_UUID_ID_PARAMETERS`` with the reason recorded there.
    """
    properties = (tool.parameters or {}).get("properties", {})
    return [
        name
        for name in properties
        if (name == "tool" or name.endswith("_id") or name.endswith("_ids"))
        and name not in NON_UUID_ID_PARAMETERS
    ]


def _rule_parameters(tool: object) -> list[str]:
    """ID parameters that must carry the full verbatim-ID sentence."""
    return [name for name in _id_parameters(tool) if name not in UUID_OR_NAME_PARAMETERS]


def _uuid_or_name_parameters(tool: object) -> list[str]:
    """ID parameters that accept a name as well as a UUID."""
    return [name for name in _id_parameters(tool) if name in UUID_OR_NAME_PARAMETERS]


ID_TAKING_TOOLS = sorted(
    name for name, tool in _REGISTERED_TOOLS.items() if _id_parameters(tool)
)


@pytest.mark.parametrize("tool_name", ID_TAKING_TOOLS)
def test_every_id_parameter_documents_the_rule(
    tool_name: str, registered_tools: dict[str, object]
) -> None:
    """Each ID parameter's description carries its contract, exactly once."""
    tool = registered_tools[tool_name]
    id_params = _id_parameters(tool)
    rule_params = _rule_parameters(tool)
    name_params = _uuid_or_name_parameters(tool)
    description = _normalize(tool.description or "")

    assert id_params, f"{tool_name} was selected without an ID parameter"
    assert description.count(ID_VERBATIM_RULE) == len(rule_params), (
        f"{tool_name} has {len(rule_params)} UUID parameter(s) {rule_params} but its "
        f"description contains the verbatim-ID rule "
        f"{description.count(ID_VERBATIM_RULE)} time(s)"
    )
    assert description.count(UUID_OR_NAME_RULE) == len(name_params), (
        f"{tool_name} has {len(name_params)} UUID-or-name parameter(s) {name_params} "
        f"but its description contains the dual-form rule "
        f"{description.count(UUID_OR_NAME_RULE)} time(s)"
    )
    # The fingerprint guards against a second, paraphrased wording appearing
    # alongside the canonical sentence.
    assert (tool.description or "").count(_RULE_FINGERPRINT) == len(rule_params), (
        f"{tool_name} contains a non-canonical id contract wording"
    )


@pytest.mark.parametrize("tool_name", ID_TAKING_TOOLS)
def test_rule_text_is_byte_identical_across_tools(
    tool_name: str, registered_tools: dict[str, object]
) -> None:
    """Every occurrence uses the identical sentence and line breaks."""
    tool = registered_tools[tool_name]
    description = tool.description or ""
    occurrences = _RULE_OCCURRENCE_RE.findall(description)

    assert len(occurrences) == len(_rule_parameters(tool)), (
        f"{tool_name} has fewer rule occurrences than UUID parameters"
    )
    for occurrence in occurrences:
        assert _normalize(occurrence) == ID_VERBATIM_RULE, (
            f"{tool_name} contains a paraphrased id contract"
        )
        # Same words, same line breaks; only leading indentation may differ.
        assert tuple(line.strip() for line in occurrence.splitlines()) == ID_RULE_LINES


def test_id_taking_tool_discovery_is_not_empty() -> None:
    """Guard the dynamic discovery: an empty set would make the suite vacuous."""
    assert ID_TAKING_TOOLS, "no ID-taking MCP tools were discovered"


def test_memory_state_renders_full_id() -> None:
    """The decision-prompt candidate state must not truncate an id to 8 chars."""
    memory_id = "6f1c2a9e-1234-4abc-9def-0123456789ab"
    text = _memory_state(
        {"id": memory_id, "tags": [], "type": "technical", "content": "body"}
    )

    assert f"Id: {memory_id}" in text
    assert f"Id: {memory_id[:8]} |" not in text
