"""Regression tests for removing the org-global built-in workflow path.

The per-user model (migration 177 + ``lucent.builtin_workflows``) made every
built-in workflow a normal user-owned row. That deleted the mechanism that
seeded built-ins once per organization / once for the daemon's bound service
org and fanned a single run out across users.

These tests are pure import/introspection checks — no database, no network, no
daemon process. They prove the legacy surface is gone and that built-in work
gating now keys off the durable ``builtin_key`` instead of an editable title,
so a renamed copy still short-circuits correctly.
"""

from __future__ import annotations

import asyncio
import importlib

import pytest


def test_org_global_vitality_seeder_is_gone():
    """The retired org-global vitality workflow seeder must not exist."""
    module = importlib.import_module("lucent.api.system_schedules")
    assert not hasattr(module, "retire_vitality_scoring_workflow_schedules")


def test_dead_procedural_consolidation_branch_is_gone():
    """Procedural Consolidation was never a seeded built-in; its check is dead."""
    from lucent.db.schedules import ScheduleRepository

    assert not hasattr(ScheduleRepository, "procedural_consolidation_has_work")


def test_has_work_keys_on_builtin_key_not_title():
    """A renamed built-in still resolves by its durable ``builtin_key``."""
    from lucent.db.schedules import ScheduleRepository

    repo = ScheduleRepository(pool=None)
    seen: list[str] = []

    async def fake_cognitive(org_id, *, schedule_id=None, user_id=None):
        seen.append(org_id)
        return True

    repo.cognitive_planning_has_work = fake_cognitive

    result = asyncio.run(
        repo.built_in_schedule_has_work(
            "Cognitive Planning (renamed)", "org-1", builtin_key="cognitive_planning"
        )
    )

    assert result is True
    assert seen == ["org-1"]


def test_has_work_returns_none_for_unknown_builtin():
    """Ordinary user workflows are not gated by a built-in work check."""
    from lucent.db.schedules import ScheduleRepository

    repo = ScheduleRepository(pool=None)
    assert (
        asyncio.run(
            repo.built_in_schedule_has_work("My own workflow", "org-1")
        )
        is None
    )


@pytest.mark.parametrize(
    "key, method",
    [
        ("learning_extraction", "learning_extraction_has_work"),
        ("cognitive_planning", "cognitive_planning_has_work"),
    ],
)
def test_every_seeded_builtin_key_is_dispatchable(key, method):
    """Every key in the per-user built-in set has a work check under its key."""
    from lucent.builtin_workflows import BUILTIN_WORKFLOW_KEYS
    from lucent.db.schedules import ScheduleRepository

    assert key in BUILTIN_WORKFLOW_KEYS
    assert hasattr(ScheduleRepository, method)


def test_retired_compression_and_shadow_scoring_are_gone():
    """Experience Compression and Shadow Forget Scoring are no longer built-ins."""
    from lucent.builtin_workflows import BUILTIN_WORKFLOW_KEYS
    from lucent.db.schedules import ScheduleRepository

    assert set(BUILTIN_WORKFLOW_KEYS) == {
        "cognitive_planning",
        "learning_extraction",
    }
    assert "experience_compression" not in BUILTIN_WORKFLOW_KEYS
    assert "shadow_forget_scoring" not in BUILTIN_WORKFLOW_KEYS
    assert not hasattr(ScheduleRepository, "experience_compression_has_work")
    assert not hasattr(ScheduleRepository, "shadow_forget_scoring_has_work")
