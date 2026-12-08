"""Adversarial proof for the schedule system-protection gate (request deliverable).

Each test pins one of the five required boundary properties:

  (a) a non-privileged caller mutating a SYSTEM schedule is refused (403 at the
      API, ValueError at the repository) — the guard fires.
  (b) the SAME caller mutating their OWN non-system schedule still succeeds —
      the fix did not over-refuse.
  (c) the daemon still dispatches the Stale Task Reaper: the system-plane
      enumeration returns the row with no user filter and mark_schedule_run
      advances it — the carve-out survives.
  (d) a caller mutating ANOTHER user's non-system schedule is refused exactly
      as before (404 at the API, no row change) — no regression.
  (e) a refused mutation leaves the schedule row byte-identical — no partial
      write.

These complement (do not replace) the existing suite:
  tests/test_builtin_protection.py::TestScheduleSystemProtection / APIProtection
  tests/test_server_system_schedules.py (seeding + dispatch)
The (d)-mutation and (e)-snapshot properties had no dedicated test before this
file; they are added here.
"""

import contextlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.api.deps import CurrentUser, get_current_user
from lucent.api.system_schedules import STALE_TASK_REAPER_TITLE
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.pool import clear_tenant_scope, set_tenant_scope
from lucent.db.schedules import ScheduleRepository

pytestmark = pytest.mark.integration


@contextlib.contextmanager
def _system_scope():
    """Bind the ambient system tenant scope the real reaper loop runs under.

    get_due_server_system_schedules calls scoped_acquire(organization_id=None),
    which fails closed unless the role is a permissive branch (daemon/system).
    Production binds set_tenant_scope(role="system") around the reaper loop; we
    reproduce that exact context here.
    """
    set_tenant_scope(user_id=None, organization_id=None, role="system")
    try:
        yield
    finally:
        clear_tenant_scope()


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def authz_org(db_pool):
    """Org with owner, daemon, and two plain members.

    Members are ordinary non-privileged callers; the guard key is
    ``requester_role != "daemon"`` for humans, so a member stands in for the
    generic non-privileged caller in (a) and (d).
    """
    tag = str(uuid4())[:8]
    org = await OrganizationRepository(db_pool).create(name=f"authz_{tag}_org")
    urepo = UserRepository(db_pool)

    async def mk(role, ext):
        return await urepo.create(
            external_id=f"authz_{tag}_{ext}",
            provider="local",
            organization_id=org["id"],
            email=f"authz_{tag}_{ext}@test.com",
            display_name=ext,
            role=role,
        )

    users = {
        "owner": await mk("owner", "owner"),
        "daemon": await mk("daemon", "daemon"),
        "member": await mk("member", "member"),
        "member2": await mk("member", "member2"),
    }
    yield {"org": org, "users": users, "tag": tag}

    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM schedule_runs WHERE schedule_id IN "
            "(SELECT id FROM schedules WHERE organization_id = $1)",
            org["id"],
        )
        await conn.execute("DELETE FROM schedules WHERE organization_id = $1", org["id"])
        await conn.execute("DELETE FROM users WHERE organization_id = $1", org["id"])
        await conn.execute("DELETE FROM organizations WHERE id = $1", org["id"])


async def _mk_schedule(db_pool, org_id, owner_id, title, *, is_system=False):
    repo = ScheduleRepository(db_pool)
    sched = await repo.create_schedule(
        title=title,
        org_id=str(org_id),
        schedule_type="interval",
        interval_seconds=3600,
        description="orig",
        agent_type="code",
        created_by=str(owner_id),
        user_id=str(owner_id),
    )
    if is_system:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE schedules SET is_system = true WHERE id = $1", sched["id"]
            )
    return sched


def _client_for_user(user):
    """httpx client authenticated as *user* against the real app."""

    class _Ctx:
        async def __aenter__(self):
            app = create_app()
            fake = CurrentUser(
                id=user["id"],
                organization_id=user["organization_id"],
                role=user.get("role", "member"),
                email=user.get("email"),
                display_name=user.get("display_name"),
                auth_method="api_key",
                api_key_scopes=["read", "write"],
            )

            async def _override():
                return fake

            app.dependency_overrides[get_current_user] = _override
            self._app = app
            self._client = httpx.AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            )
            return await self._client.__aenter__()

        async def __aexit__(self, *a):
            await self._client.__aexit__(*a)
            self._app.dependency_overrides.clear()

    return _Ctx()


async def _row(db_pool, schedule_id):
    async with db_pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM schedules WHERE id = $1", schedule_id)
        return dict(r) if r else None


# ── (a) non-privileged caller mutating a SYSTEM schedule → 403 ───────────────


class TestNonPrivilegedBlockedFromSystemSchedule:
    async def test_daemon_put_system_schedule_is_403(self, db_pool, authz_org):
        """Case (a), canonical 403: the daemon is the non-privileged caller the
        system-protection gate exists to refuse. It owns this system row (so it
        clears the route's owner pre-read) and still gets 403 from the guard."""
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["daemon"]["id"],
            f"{authz_org['tag']}_a_sys", is_system=True,
        )
        async with _client_for_user(users["daemon"]) as c:
            resp = await c.put(
                f"/api/schedules/{sched['id']}", json={"description": "hacked"}
            )
        assert resp.status_code == 403
        assert "Built-in" in resp.json()["detail"]
        # row untouched
        row = await _row(db_pool, sched["id"])
        assert row["description"] == "orig"

    async def test_daemon_toggle_system_schedule_is_403(self, db_pool, authz_org):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["daemon"]["id"],
            f"{authz_org['tag']}_a_sys_toggle", is_system=True,
        )
        async with _client_for_user(users["daemon"]) as c:
            resp = await c.post(
                f"/api/schedules/{sched['id']}/toggle", json={"enabled": False}
            )
        assert resp.status_code == 403

    async def test_member_put_foreign_system_schedule_refused(
        self, db_pool, authz_org
    ):
        """A plain member hitting a foreign SYSTEM row is refused earlier, at
        the route's owner-scope pre-read: 404, indistinct from a nonexistent id
        (no existence leak) — and critically NOT a silent 200. Both are
        refusals; neither writes."""
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["owner"]["id"],
            f"{authz_org['tag']}_a_member_sys", is_system=True,
        )
        async with _client_for_user(users["member"]) as c:
            resp = await c.put(
                f"/api/schedules/{sched['id']}", json={"description": "hacked"}
            )
        assert resp.status_code == 404
        row = await _row(db_pool, sched["id"])
        assert row["description"] == "orig"

    async def test_daemon_repo_update_system_schedule_raises(self, db_pool, authz_org):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["daemon"]["id"],
            f"{authz_org['tag']}_a_daemon_sys", is_system=True,
        )
        repo = ScheduleRepository(db_pool)
        with pytest.raises(ValueError, match="Built-in"):
            await repo.update_schedule(
                sched["id"], str(org["id"]),
                requester_role="daemon", user_id=str(users["daemon"]["id"]),
                description="hacked",
            )

    async def test_daemon_blocked_from_human_owned_system_schedule(
        self, db_pool, authz_org
    ):
        """The real reaper shape: a system row owned by a HUMAN is still refused
        to the daemon's guarded mutation path."""
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["owner"]["id"],
            f"{authz_org['tag']}_a_human_sys", is_system=True,
        )
        repo = ScheduleRepository(db_pool)
        with pytest.raises(ValueError, match="Built-in"):
            await repo.update_schedule(
                sched["id"], str(org["id"]),
                requester_role="daemon", user_id=str(users["daemon"]["id"]),
                description="hacked",
            )


# ── (b) same caller, OWN non-system schedule → still succeeds ────────────────


class TestOwnNonSystemStillWorks:
    async def test_member_put_own_schedule_is_200(self, db_pool, authz_org):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["member"]["id"],
            f"{authz_org['tag']}_b_own", is_system=False,
        )
        async with _client_for_user(users["member"]) as c:
            resp = await c.put(
                f"/api/schedules/{sched['id']}", json={"description": "mine"}
            )
        assert resp.status_code == 200
        assert resp.json()["description"] == "mine"

    async def test_daemon_repo_update_own_non_system_succeeds(self, db_pool, authz_org):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["daemon"]["id"],
            f"{authz_org['tag']}_b_daemon_own", is_system=False,
        )
        repo = ScheduleRepository(db_pool)
        updated = await repo.update_schedule(
            sched["id"], str(org["id"]),
            requester_role="daemon", user_id=str(users["daemon"]["id"]),
            description="daemon own",
        )
        assert updated is not None
        assert updated["description"] == "daemon own"


# ── (c) daemon still dispatches the Stale Task Reaper (carve-out) ───────────


class TestReaperCarveOut:
    async def test_system_enumeration_has_no_user_filter_and_advances(
        self, db_pool, authz_org
    ):
        """get_due_server_system_schedules returns a human-owned due system row
        (no user filter) and mark_schedule_run — the reaper's dispatch path —
        still advances it, because it does not go through the guarded
        update_schedule."""
        org, users = authz_org["org"], authz_org["users"]
        repo = ScheduleRepository(db_pool)
        due_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        reaper = await repo.create_schedule(
            title=STALE_TASK_REAPER_TITLE,
            org_id=str(org["id"]),
            schedule_type="interval",
            interval_seconds=300,
            description="reaper",
            agent_type="code",
            created_by=str(users["owner"]["id"]),
            user_id=str(users["owner"]["id"]),
            trigger_config={"execution_mode": "server_side", "schedule_type": "interval"},
            next_run_at=due_at,
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE schedules SET is_system = true WHERE id = $1", reaper["id"]
            )

        with _system_scope():
            due = await repo.get_due_server_system_schedules()
        hit = [d for d in due if d["id"] == reaper["id"]]
        assert hit, "reaper row must be enumerated with no user filter"
        assert str(hit[0]["user_id"]) == str(users["owner"]["id"])

        run = await repo.mark_schedule_run(
            reaper["id"], force=True,
            user_id=str(users["owner"]["id"]), org_id=str(org["id"]),
        )
        assert run is not None, "reaper dispatch must still advance the schedule"


# ── (d) another user's NON-system schedule → refused, no regression ─────────


class TestOtherUsersScheduleMutationRefused:
    async def test_member_put_foreign_schedule_is_404_and_unchanged(
        self, db_pool, authz_org
    ):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["member2"]["id"],
            f"{authz_org['tag']}_d_foreign", is_system=False,
        )
        async with _client_for_user(users["member"]) as c:
            resp = await c.put(
                f"/api/schedules/{sched['id']}", json={"description": "steal"}
            )
        # Same 404 as a nonexistent id — no existence leak, no write.
        assert resp.status_code == 404
        row = await _row(db_pool, sched["id"])
        assert row["description"] == "orig"

    async def test_member_repo_update_foreign_schedule_returns_none(
        self, db_pool, authz_org
    ):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["member2"]["id"],
            f"{authz_org['tag']}_d_foreign_repo", is_system=False,
        )
        repo = ScheduleRepository(db_pool)
        result = await repo.update_schedule(
            sched["id"], str(org["id"]),
            requester_role="member", user_id=str(users["member"]["id"]),
            description="steal",
        )
        assert result is None
        row = await _row(db_pool, sched["id"])
        assert row["description"] == "orig"


# ── (e) refused mutation leaves the row byte-identical ──────────────────────


class TestNoPartialWriteOnRefusal:
    async def test_refused_system_mutation_leaves_row_identical(
        self, db_pool, authz_org
    ):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["daemon"]["id"],
            f"{authz_org['tag']}_e_snap", is_system=True,
        )
        before = await _row(db_pool, sched["id"])

        repo = ScheduleRepository(db_pool)
        with pytest.raises(ValueError):
            await repo.update_schedule(
                sched["id"], str(org["id"]),
                requester_role="daemon", user_id=str(users["daemon"]["id"]),
                description="HACK",
                enabled=False,
                cron_expression="* * * * *",
            )

        after = await _row(db_pool, sched["id"])
        assert after == before, "refused mutation must not partially write"

    async def test_refused_foreign_mutation_leaves_row_identical(
        self, db_pool, authz_org
    ):
        org, users = authz_org["org"], authz_org["users"]
        sched = await _mk_schedule(
            db_pool, org["id"], users["member2"]["id"],
            f"{authz_org['tag']}_e_foreign_snap", is_system=False,
        )
        before = await _row(db_pool, sched["id"])

        repo = ScheduleRepository(db_pool)
        await repo.update_schedule(
            sched["id"], str(org["id"]),
            requester_role="member", user_id=str(users["member"]["id"]),
            description="HACK", enabled=False,
        )

        after = await _row(db_pool, sched["id"])
        assert after == before
