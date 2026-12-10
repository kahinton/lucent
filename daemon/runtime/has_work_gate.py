"""Fail-closed has-work gate at the model boundary.

The schedule trigger already asks ``built_in_schedule_has_work`` before it
materializes a request, but that only covers work created *by this trigger*.
A task can already be pending when this code lands, be created by another
path, or be reached by the daemon's direct cognitive/autonomic loops — all of
which used to open an LLM session unconditionally. This module puts the same
predicate immediately in front of those sessions.

The gate is deliberately **fail closed**: when the predicate cannot be
evaluated — an exception, no resolvable ``schedule_id``, an unreadable own
org — the answer is "no session". Burning a session to discover there was
nothing to do is the bug this closes.

The work predicates themselves are reused from
:class:`lucent.db.schedules.ScheduleRepository`; this module only resolves the
row whose ``schedule_id`` scopes the learning-extraction window and turns the
answer into an auditable decision. It never re-implements the checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Seeded built-in titles -> durable key. Every other title is not gated.
#: Kept in sync with ``lucent.db.schedules._BUILTIN_WORK_TITLE_FALLBACK``;
#: that mapping remains authoritative and this one only recognises a task
#: before its schedule row can be looked up.
BUILTIN_TASK_TITLES: dict[str, str] = {
    "Cognitive Planning": "cognitive_planning",
    "Learning Extraction": "learning_extraction",
}


@dataclass(frozen=True)
class GateDecision:
    """Outcome of one has-work evaluation at a session boundary."""

    gated: bool
    has_work: bool
    reason: str
    builtin_key: str | None = None
    schedule_id: str | None = None
    error: str | None = None

    @property
    def allows_session(self) -> bool:
        """Only a non-built-in task, or a built-in with real work, may run."""
        return (not self.gated) or self.has_work

    def skip_payload(self, **ids: Any) -> dict[str, Any]:
        """The auditable ``no_eligible_work``-style marker.

        Mirrors the trigger-path ``schedule.skipped`` payload so a skip at the
        model boundary can be found with the same query.
        """
        payload: dict[str, Any] = {
            "event_type": "builtin_gate.skipped",
            "reason": self.reason,
            "builtin_key": self.builtin_key,
            "schedule_id": self.schedule_id,
            "candidate_count": (
                0 if self.has_work is False and self.reason != "gate_error" else None
            ),
        }
        if self.error:
            payload["error"] = self.error
        payload.update({key: value for key, value in ids.items() if value is not None})
        return payload


def builtin_key_for_title(title: str | None) -> str | None:
    """Return the durable built-in key for a seeded task title, else ``None``."""
    return BUILTIN_TASK_TITLES.get((title or "").strip())


def _gate_error(
    builtin_key: str,
    exc: Exception,
    schedule_id: str | None = None,
) -> GateDecision:
    return GateDecision(
        gated=True,
        has_work=False,
        reason="gate_error",
        builtin_key=builtin_key,
        schedule_id=schedule_id,
        error=f"{type(exc).__name__}: {exc}",
    )


async def _repository():
    from lucent.db import get_pool
    from lucent.db.schedules import ScheduleRepository

    return ScheduleRepository(await get_pool())


async def evaluate_task_gate(
    *,
    org_id: str | None,
    user_id: str | None,
    title: str | None,
) -> GateDecision:
    """Gate one tracked task before its session is created.

    The task title is the only durable signal available at dispatch time;
    built-in titles are reserved by the seeded rows. The owner's row is
    resolved first so the predicate is evaluated with its ``schedule_id``.
    """
    key = builtin_key_for_title(title)
    if key is None:
        return GateDecision(gated=False, has_work=True, reason="not_builtin")
    if not org_id or not user_id:
        return GateDecision(
            gated=True, has_work=False, reason="missing_schedule_id", builtin_key=key
        )
    try:
        repo = await _repository()
        row = await repo.find_built_in_schedule_for_owner(
            org_id, user_id=user_id, builtin_key=key
        )
    except Exception as exc:  # noqa: BLE001 — fail closed on any read failure
        return _gate_error(key, exc)
    if not row or not row.get("id"):
        return GateDecision(
            gated=True, has_work=False, reason="missing_schedule_id", builtin_key=key
        )
    schedule_id = str(row["id"])
    try:
        has_work = await repo.built_in_schedule_has_work(
            str(row.get("title") or title),
            org_id,
            builtin_key=row.get("builtin_key") or key,
            schedule_id=schedule_id,
            user_id=user_id,
        )
    except Exception as exc:  # noqa: BLE001 — fail closed on any read failure
        return _gate_error(key, exc, schedule_id)
    if has_work is None:
        return GateDecision(
            gated=True,
            has_work=False,
            reason="unknown_builtin",
            builtin_key=key,
            schedule_id=schedule_id,
        )
    return GateDecision(
        gated=True,
        has_work=bool(has_work),
        reason="has_work" if has_work else "no_eligible_work",
        builtin_key=key,
        schedule_id=schedule_id,
    )


async def evaluate_org_gate(
    *,
    org_id: str | None,
    builtin_key: str,
) -> GateDecision:
    """Gate an org-wide direct loop (cognitive cycle, autonomic extraction).

    These loops have no owning user, so every enabled per-user row is checked
    with its own ``schedule_id`` window. Any row reporting work permits the
    session; no rows, all-false, or an unreadable state fails closed.
    """
    if not org_id:
        return GateDecision(
            gated=True, has_work=False, reason="unreadable_org", builtin_key=builtin_key
        )
    try:
        repo = await _repository()
        rows = await repo.find_built_in_schedules_for_org(
            org_id, builtin_key=builtin_key
        )
    except Exception as exc:  # noqa: BLE001 — fail closed on any read failure
        return _gate_error(builtin_key, exc)
    if not rows:
        return GateDecision(
            gated=True, has_work=False, reason="missing_schedule_id", builtin_key=builtin_key
        )

    failure: GateDecision | None = None
    for row in rows:
        schedule_id = str(row.get("id") or "")
        if not schedule_id:
            failure = GateDecision(
                gated=True,
                has_work=False,
                reason="missing_schedule_id",
                builtin_key=builtin_key,
            )
            continue
        owner = row.get("user_id")
        try:
            has_work = await repo.built_in_schedule_has_work(
                str(row.get("title") or ""),
                org_id,
                builtin_key=row.get("builtin_key") or builtin_key,
                schedule_id=schedule_id,
                user_id=str(owner) if owner else None,
            )
        except Exception as exc:  # noqa: BLE001 — fail closed on this row's read
            failure = _gate_error(builtin_key, exc, schedule_id)
            continue
        if has_work:
            return GateDecision(
                gated=True,
                has_work=True,
                reason="has_work",
                builtin_key=builtin_key,
                schedule_id=schedule_id,
            )
        if has_work is None:
            failure = GateDecision(
                gated=True,
                has_work=False,
                reason="unknown_builtin",
                builtin_key=builtin_key,
                schedule_id=schedule_id,
            )
    # Any unresolved row means the all-false conclusion is not trustworthy.
    return failure or GateDecision(
        gated=True, has_work=False, reason="no_eligible_work", builtin_key=builtin_key
    )
