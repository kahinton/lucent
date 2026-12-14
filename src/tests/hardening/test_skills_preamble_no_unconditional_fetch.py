"""Regression: the composed skills preamble must not instruct an unconditional
by-id skill fetch.

Site: ``src/lucent/llm/agent_composition.py::_SKILLS_INTRO`` (rendered into every
agent prompt by ``render_skills_section``). Skill content already arrives in the
context as ``<skill_content name="X">`` blocks; the by-id ``get_skill_definition``
call returns 403 for any skill not granted to the agent, and its error body invites
an action a scoped agent context cannot perform. So the preamble must state the
inline blocks as the primary means and scope the by-id call to a skill the agent
has confirmed is granted and which is not already in its context.

Pure string assertion over the composed output — no model, no network.
"""

from __future__ import annotations

from lucent.llm.agent_composition import render_skills_section


def _intro() -> str:
    # One skill, no description, so the rendered suffix is empty and the intro
    # sentence is the only prose under test.
    return render_skills_section([{"id": "skill-1", "name": "demo", "description": None}])


def test_preamble_does_not_instruct_unconditional_by_id_fetch():
    intro = _intro()
    # The old unconditional directive, verbatim. Must be gone.
    assert "Before doing work that matches a skill, call" not in intro
    assert "to load its full instructions, then follow them" not in intro


def test_preamble_states_inline_skill_content_as_primary_means():
    intro = _intro()
    assert "<skill_content" in intro


def test_preamble_scopes_the_by_id_call_to_granted_and_absent():
    intro = _intro()
    # The tool name survives, but only under the grant/absence precondition.
    assert "get_skill_definition" in intro
    assert "confirmed is granted" in intro
    assert "not already present in your context" in intro


def test_preamble_keeps_the_do_not_guess_imperative():
    intro = _intro()
    assert "Do not guess a skill's contents from its name" in intro
