"""Route-level owner scoping: a foreign workflow id is indistinguishable from a
nonexistent one.

The API and web handlers share the same choke points — ``_get_schedule_for_api``
and ``_get_schedule_for_web``. Both must query with the caller's own ``user_id``
and no creator/daemon widening argument. When the repository returns ``None``
(a foreign id or a nonexistent id alike), the route answers the same 404, so
another user's workflow id cannot be distinguished from an id that does not
exist.

Deterministic, no database: the repository is replaced with a recorder.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from lucent.api.deps import CurrentUser

ORG = uuid.UUID("0f9abaa4-7489-47ab-8d6c-7c5be8d69d51")
USER_A = uuid.UUID("7b2129ec-392c-4787-85b7-184ae8c23ed4")
USER_B = uuid.UUID("11111111-2222-3333-4444-555555555555")
FOREIGN_WF = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MISSING_WF = "ffffffff-ffff-ffff-ffff-ffffffffffff"


def _user(user_id: uuid.UUID, *, role: str = "owner") -> CurrentUser:
    return CurrentUser(
        id=user_id,
        organization_id=ORG,
        role=role,
        email=None,
        display_name=None,
    )


class RecordingRepo:
    """Stand-in for ScheduleRepository that records the scope it was given."""

    def __init__(self, pool, result=None):
        self.pool = pool
        self.result = result
        self.calls: list[tuple] = []

    async def get_schedule(self, schedule_id, org_id, **kwargs):
        self.calls.append((schedule_id, org_id, kwargs))
        return self.result

    async def get_schedule_with_runs(self, schedule_id, org_id, **kwargs):
        self.calls.append((schedule_id, org_id, kwargs))
        return self.result


@pytest.fixture
def recording(monkeypatch):
    """Patch the repository factory used by the route helpers."""
    import lucent.db.schedules as sched_mod

    holder = {}

    def _install(result=None):
        repo = RecordingRepo(object(), result=result)
        holder["repo"] = repo
        monkeypatch.setattr(sched_mod, "ScheduleRepository", lambda pool: repo)
        return repo

    return _install


@pytest.mark.asyncio
async def test_api_helper_scopes_to_caller_and_passes_no_creator_widening(recording):
    from lucent.api.routers.schedules import _get_schedule_for_api

    repo = recording(None)
    assert await _get_schedule_for_api(object(), FOREIGN_WF, _user(USER_B)) is None
    assert repo.calls == [(FOREIGN_WF, str(ORG), {"user_id": str(USER_B)})]


@pytest.mark.asyncio
async def test_web_helper_scopes_to_caller_and_passes_no_creator_widening(recording):
    from lucent.web.routes.schedules import _get_schedule_for_web

    repo = recording(None)
    assert await _get_schedule_for_web(object(), _user(USER_B), FOREIGN_WF) is None
    assert repo.calls == [(FOREIGN_WF, str(ORG), {"user_id": str(USER_B)})]


@pytest.mark.asyncio
async def test_foreign_and_nonexistent_ids_return_identical_404(recording):
    from lucent.api.routers.schedules import get_schedule

    repo = recording(None)

    with pytest.raises(HTTPException) as foreign:
        await get_schedule(FOREIGN_WF, _user(USER_B), pool=object())
    with pytest.raises(HTTPException) as missing:
        await get_schedule(MISSING_WF, _user(USER_B), pool=object())

    assert foreign.value.status_code == missing.value.status_code == 404
    assert foreign.value.detail == missing.value.detail
    # Both probes carried the same owner scope and nothing else.
    assert [c[2] for c in repo.calls] == [{"user_id": str(USER_B)}] * 2


@pytest.mark.asyncio
async def test_daemon_route_uses_owner_scoped_fetch_not_org_wide(recording):
    """An admin/owner principal is still owner-scoped: no org-wide management read."""
    from lucent.api.routers.schedules import _get_schedule_for_api

    repo = recording(None)
    await _get_schedule_for_api(object(), FOREIGN_WF, _user(USER_B, role="admin"))
    # If this ever falls back to a creator/daemon clause, the kwargs grow.
    assert repo.calls[0][2] == {"user_id": str(USER_B)}
