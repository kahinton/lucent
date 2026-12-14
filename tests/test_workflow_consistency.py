"""Workflow consistency tests for Phase 4 critical paths."""

import asyncio
import json
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from lucent.api.app import create_app
from lucent.api.deps import CurrentUser, get_current_user
from lucent.db import OrganizationRepository, UserRepository
from lucent.db.requests import RequestRepository
from lucent.model_registry import ModelInfo
from lucent.models.validation import (
    PROHIBITED_TAG_MAP,
    normalize_tags,
    validate_memory_content_quality,
)


@pytest_asyncio.fixture
async def wf_prefix(db_pool, delete_test_organizations):
    """Unique prefix and cleanup for workflow consistency tests."""
    test_id = str(uuid4())[:8]
    prefix = f"test_wf_{test_id}_"
    yield prefix

    async with db_pool.acquire() as conn:
        await delete_test_organizations(conn, [f"{prefix}%"])


@pytest_asyncio.fixture
async def wf_org(db_pool, wf_prefix):
    repo = OrganizationRepository(db_pool)
    return await repo.create(name=f"{wf_prefix}org")


@pytest_asyncio.fixture
async def wf_user(db_pool, wf_org, wf_prefix):
    repo = UserRepository(db_pool)
    return await repo.create(
        external_id=f"{wf_prefix}user",
        provider="local",
        organization_id=wf_org["id"],
        email=f"{wf_prefix}user@test.com",
        display_name=f"{wf_prefix}User",
    )


@pytest_asyncio.fixture
async def wf_user_b(db_pool, wf_org, wf_prefix):
    repo = UserRepository(db_pool)
    return await repo.create(
        external_id=f"{wf_prefix}user_b",
        provider="local",
        organization_id=wf_org["id"],
        email=f"{wf_prefix}userb@test.com",
        display_name=f"{wf_prefix}UserB",
    )


@pytest_asyncio.fixture
async def wf_daemon_user(db_pool, wf_org):
    """The organization's own daemon identity.

    Every organization is provisioned with exactly one `daemon-service:{org_id}`
    user by `OrganizationRepository.create()`, so this reuses it rather than
    inventing a second one. (The bare legacy `daemon-service` account is retired
    and is no longer recognized anywhere.)
    """
    row = await db_pool.fetchrow(
        "SELECT id, external_id, provider, organization_id, email, display_name, "
        "       role, is_active, created_at, updated_at, last_login_at "
        "FROM users WHERE external_id = $1",
        f"daemon-service:{wf_org['id']}",
    )
    assert row is not None, "organization should have been provisioned with a daemon user"
    return dict(row)


async def _make_client(user, scopes=None, external_id_override=None):
    app = create_app()
    fake_user = CurrentUser(
        id=user["id"],
        organization_id=user["organization_id"],
        role=user.get("role", "member"),
        email=user.get("email"),
        display_name=user.get("display_name"),
        auth_method="api_key",
        api_key_scopes=scopes or ["read", "write", "daemon-tasks"],
        external_id=external_id_override or user.get("external_id"),
    )

    async def override():
        return fake_user

    app.dependency_overrides[get_current_user] = override
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    return client, app


@pytest_asyncio.fixture
async def wf_client(wf_user):
    client, app = await _make_client(wf_user)
    async with client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def wf_client_b(wf_user_b):
    client, app = await _make_client(wf_user_b)
    async with client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def wf_daemon_client(wf_daemon_user):
    client, app = await _make_client(
        wf_daemon_user,
        external_id_override=f"daemon-service:{wf_daemon_user['organization_id']}",
    )
    async with client:
        yield client
    app.dependency_overrides.clear()


class WorkflowRequestRepository(RequestRepository):
    def __init__(self, pool, default_created_by):
        super().__init__(pool)
        self.default_created_by = default_created_by

    async def create_request(self, *args, **kwargs):
        kwargs.setdefault("created_by", self.default_created_by)
        return await super().create_request(*args, **kwargs)


@pytest_asyncio.fixture
async def wf_repo(db_pool, wf_user):
    return WorkflowRequestRepository(db_pool, str(wf_user["id"]))


async def _create_task(wf_repo, org_id, request_id, title="Task"):
    return await wf_repo.create_task(
        request_id=request_id,
        title=title,
        org_id=org_id,
        description="workflow test task",
        agent_type="code",
    )


async def _create_active_agent_definition(db_pool, org_id, name="code"):
    async with db_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO agent_definitions (name, organization_id, content, status, scope)
               VALUES ($1, $2, $3, 'active', 'built-in')
               ON CONFLICT (name, organization_id) DO UPDATE SET status = 'active'""",
            name,
            org_id,
            "test definition",
        )


class TestTagNormalization:
    def test_replaces_prohibited_tags_with_canonical_tags(self):
        tags = ["awaiting-approval", "user-approved", "from-daemon"]
        assert normalize_tags(tags) == ["needs-review", "feedback-approved", "daemon"]

    def test_adds_daemon_tag_when_daemon_caller(self):
        assert normalize_tags(["needs-review"], is_daemon=True) == ["needs-review", "daemon"]

    def test_keeps_already_correct_tags(self):
        tags = ["needs-review", "feedback-approved", "daemon", "custom"]
        assert normalize_tags(tags) == tags

    def test_normalizes_tag_shape_and_milestones(self):
        tags = [" M5 ", "pending_review", "Go To Market", "m05"]
        assert normalize_tags(tags) == ["milestone-5", "needs-review", "go-to-market"]

    @pytest.mark.parametrize("prohibited,canonical", PROHIBITED_TAG_MAP.items())
    def test_all_prohibited_tag_map_entries_are_handled(self, prohibited, canonical):
        assert normalize_tags([prohibited]) == [canonical]

    def test_technical_memory_requires_metadata_anchor(self):
        with pytest.raises(ValueError, match="metadata.category"):
            validate_memory_content_quality(
                "technical",
                "Uses repository pattern with asyncpg pools.",
                metadata={},
                tags=["daemon"],
            )

    def test_technical_memory_treats_non_dict_metadata_as_unanchored(self):
        with pytest.raises(ValueError, match="metadata.category"):
            validate_memory_content_quality(
                "technical",
                "Uses repository pattern with asyncpg pools.",
                metadata="legacy bad metadata",  # type: ignore[arg-type]
                tags=["daemon"],
            )

    def test_technical_memory_accepts_legacy_json_string_metadata(self):
        validate_memory_content_quality(
            "technical",
            "Uses repository pattern with asyncpg pools.",
            metadata='{"category": "architecture"}',  # type: ignore[arg-type]
            tags=["daemon"],
        )

    def test_technical_memory_rejects_task_report_shape(self):
        with pytest.raises(ValueError, match="task report"):
            validate_memory_content_quality(
                "technical",
                "Done.\n\n## Deliverables\n\n- Branch: docs/example\n- Commit SHA: abc123",
                metadata={"category": "architecture"},
                tags=["daemon", "needs-review"],
            )

    def test_experience_memory_allows_task_report_shape(self):
        validate_memory_content_quality(
            "experience",
            "Done.\n\n## Deliverables\n\n- Branch: docs/example\n- Commit SHA: abc123",
            metadata={},
            tags=["daemon", "needs-review"],
        )


class TestTechnicalMemoryTaskReportHeuristic:
    """One ambiguous token must not reject an otherwise durable technical memory."""

    _ANCHOR = {"category": "architecture"}

    def test_single_ambiguous_marker_with_daemon_tag_is_accepted(self):
        validate_memory_content_quality(
            "technical",
            "Release builds read the source branch: v.12 from the deploy runbook.",
            metadata=self._ANCHOR,
            tags=["daemon"],
        )

    def test_two_ambiguous_markers_are_rejected(self):
        with pytest.raises(ValueError, match="task report"):
            validate_memory_content_quality(
                "technical",
                "Release builds read the source branch: v.12, and the rollout is done.",
                metadata=self._ANCHOR,
                tags=["daemon"],
            )

    @pytest.mark.parametrize("tags", [[], ["daemon"]])
    def test_structural_marker_is_rejected_regardless_of_tags(self, tags):
        with pytest.raises(ValueError, match="task report"):
            validate_memory_content_quality(
                "technical",
                "## Deliverables\n\nThe release notes live in CHANGELOG.md.",
                metadata=self._ANCHOR,
                tags=tags,
            )

    def test_two_ambiguous_markers_without_tags_are_rejected(self):
        with pytest.raises(ValueError, match="task report"):
            validate_memory_content_quality(
                "technical",
                "Open a pr: for the change, then confirm task complete.",
                metadata=self._ANCHOR,
                tags=[],
            )

    def test_missing_anchor_still_rejected_by_anchor_rule(self):
        with pytest.raises(ValueError, match="metadata.category"):
            validate_memory_content_quality(
                "technical",
                "Release builds read the source branch: v.12 from the deploy runbook.",
                metadata={},
                tags=["daemon"],
            )


class TestStatusTransitionGuards:
    @pytest.mark.asyncio
    async def test_complete_task_succeeds_for_claimed_and_running(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R", org_id=org)

        claimed_task = await _create_task(wf_repo, org, str(req["id"]), title="claimed")
        await wf_repo.claim_task(str(claimed_task["id"]), "d1", org_id=org)
        completed_claimed = await wf_repo.complete_task(str(claimed_task["id"]), "ok", org_id=org)
        assert completed_claimed is not None
        assert completed_claimed["status"] == "completed"

        running_task = await _create_task(wf_repo, org, str(req["id"]), title="running")
        await wf_repo.claim_task(str(running_task["id"]), "d1", org_id=org)
        await wf_repo.start_task(str(running_task["id"]), org_id=org)
        completed_running = await wf_repo.complete_task(str(running_task["id"]), "ok", org_id=org)
        assert completed_running is not None
        assert completed_running["status"] == "completed"

    @pytest.mark.asyncio
    async def test_complete_task_rejects_non_active_statuses(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R", org_id=org)

        pending_task = await _create_task(wf_repo, org, str(req["id"]), title="pending")
        assert await wf_repo.complete_task(str(pending_task["id"]), "x", org_id=org) is None

        completed_task = await _create_task(wf_repo, org, str(req["id"]), title="completed")
        await wf_repo.claim_task(str(completed_task["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(completed_task["id"]), "done", org_id=org)
        assert await wf_repo.complete_task(str(completed_task["id"]), "again", org_id=org) is None

        failed_task = await _create_task(wf_repo, org, str(req["id"]), title="failed")
        await wf_repo.claim_task(str(failed_task["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(failed_task["id"]), "boom", org_id=org)
        assert await wf_repo.complete_task(str(failed_task["id"]), "nope", org_id=org) is None

    @pytest.mark.asyncio
    async def test_fail_task_succeeds_for_claimed_and_running(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R", org_id=org)

        claimed_task = await _create_task(wf_repo, org, str(req["id"]), title="claimed")
        await wf_repo.claim_task(str(claimed_task["id"]), "d1", org_id=org)
        failed_claimed = await wf_repo.fail_task(str(claimed_task["id"]), "err", org_id=org)
        assert failed_claimed is not None
        assert failed_claimed["status"] == "failed"

        running_req = await wf_repo.create_request(title="R running", org_id=org)
        running_task = await _create_task(wf_repo, org, str(running_req["id"]), title="running")
        await wf_repo.claim_task(str(running_task["id"]), "d1", org_id=org)
        started = await wf_repo.start_task(str(running_task["id"]), org_id=org)
        assert started is not None
        failed_running = await wf_repo.fail_task(str(running_task["id"]), "err", org_id=org)
        assert failed_running is not None
        assert failed_running["status"] == "failed"

    @pytest.mark.asyncio
    async def test_fail_task_rejects_non_active_states(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R", org_id=org)

        pending_task = await _create_task(wf_repo, org, str(req["id"]), title="pending")
        assert await wf_repo.fail_task(str(pending_task["id"]), "x", org_id=org) is None

        completed_task = await _create_task(wf_repo, org, str(req["id"]), title="completed")
        await wf_repo.claim_task(str(completed_task["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(completed_task["id"]), "ok", org_id=org)
        assert await wf_repo.fail_task(str(completed_task["id"]), "x", org_id=org) is None

        failed_task = await _create_task(wf_repo, org, str(req["id"]), title="failed")
        await wf_repo.claim_task(str(failed_task["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(failed_task["id"]), "first", org_id=org)
        assert await wf_repo.fail_task(str(failed_task["id"]), "second", org_id=org) is None

    @pytest.mark.asyncio
    async def test_ensure_request_in_progress_accepts_planned_status(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R", org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "planned", org_id=org)
        await wf_repo._ensure_request_in_progress(str(req["id"]), org_id=org)
        updated = await wf_repo.get_request(str(req["id"]), org)
        assert updated is not None
        assert updated["status"] == "in_progress"


class TestRequestStatusReconciliation:
    @pytest.mark.asyncio
    async def test_in_progress_all_completed_becomes_completed(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R1", org_id=org)
        t1 = await _create_task(wf_repo, org, str(req["id"]), title="t1")
        t2 = await _create_task(wf_repo, org, str(req["id"]), title="t2")
        await wf_repo.claim_task(str(t1["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(t1["id"]), "ok", org_id=org)
        await wf_repo.claim_task(str(t2["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(t2["id"]), "ok", org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "in_progress", org_id=org)

        fixed = await wf_repo.reconcile_request_statuses(org_id=org)
        updated = await wf_repo.get_request(str(req["id"]), org)
        assert fixed >= 1
        assert updated["status"] == "review"

    @pytest.mark.asyncio
    async def test_in_progress_all_failed_becomes_failed(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R2", org_id=org)
        t1 = await _create_task(wf_repo, org, str(req["id"]), title="t1")
        t2 = await _create_task(wf_repo, org, str(req["id"]), title="t2")
        await wf_repo.claim_task(str(t1["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(t1["id"]), "no", org_id=org)
        await wf_repo.claim_task(str(t2["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(t2["id"]), "no", org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "in_progress", org_id=org)

        fixed = await wf_repo.reconcile_request_statuses(org_id=org)
        updated = await wf_repo.get_request(str(req["id"]), org)
        assert fixed >= 1
        assert updated["status"] == "failed"

    @pytest.mark.asyncio
    async def test_pending_with_active_tasks_becomes_in_progress(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R3", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]), title="active")
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "pending", org_id=org)

        fixed = await wf_repo.reconcile_request_statuses(org_id=org)
        updated = await wf_repo.get_request(str(req["id"]), org)
        assert fixed >= 1
        assert updated["status"] == "in_progress"

    @pytest.mark.asyncio
    async def test_needs_rework_with_completed_task_remains_needs_rework(
        self, wf_repo, wf_org
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Rework", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]), title="done")
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(task["id"]), "ok", org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "needs_rework", org_id=org)

        await wf_repo.reconcile_request_statuses(org_id=org)

        updated = await wf_repo.get_request(str(req["id"]), org)
        assert updated["status"] == "needs_rework"

    @pytest.mark.asyncio
    async def test_mixed_completed_and_running_stays_in_progress(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="R4", org_id=org)
        done_task = await _create_task(wf_repo, org, str(req["id"]), title="done")
        run_task = await _create_task(wf_repo, org, str(req["id"]), title="run")

        await wf_repo.claim_task(str(done_task["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(done_task["id"]), "ok", org_id=org)

        await wf_repo.claim_task(str(run_task["id"]), "d1", org_id=org)
        await wf_repo.start_task(str(run_task["id"]), org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "in_progress", org_id=org)

        await wf_repo.reconcile_request_statuses(org_id=org)
        updated = await wf_repo.get_request(str(req["id"]), org)
        assert updated["status"] == "in_progress"


class TestTaskCompletionBody:
    @pytest.mark.asyncio
    async def test_task_completion_accepts_json_body_with_result(self, wf_client, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Body R1", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        resp = await wf_client.post(
            f"/api/requests/tasks/{task['id']}/complete",
            json={"result": "done output"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"
        assert resp.json()["result"] == "done output"

    @pytest.mark.asyncio
    async def test_task_completion_rejects_missing_result(self, wf_client, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Body R2", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        resp = await wf_client.post(f"/api/requests/tasks/{task['id']}/complete")
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_task_failure_accepts_json_body_with_error(self, wf_client, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Body R3", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        task_id = task["id"]
        resp = await wf_client.post(
            f"/api/requests/tasks/{task_id}/fail", json={"error": "boom"}
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "failed"
        assert resp.json()["error"] == "boom"

    @pytest.mark.asyncio
    async def test_task_can_be_marked_for_manual_review_and_retried(
        self, wf_client, wf_repo, wf_org
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Body R4", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        response = await wf_client.post(
            f"/api/requests/tasks/{task['id']}/needs-review",
            json={"error": "Required tool call was missed", "result": "Draft output"},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "needs_review"
        assert response.json()["result"] == "Draft output"

        retry = await wf_client.post(f"/api/requests/tasks/{task['id']}/retry")
        assert retry.status_code == 200
        assert retry.json()["status"] == "pending"


class TestModelValidation:
    @pytest.mark.asyncio
    async def test_valid_models_accepted_during_task_creation(
        self, wf_client, wf_repo, wf_org, db_pool, monkeypatch
    ):
        from lucent import model_registry

        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Model R1", org_id=org)
        await _create_active_agent_definition(db_pool, wf_org["id"], "code")

        model_id = f"good-model-{wf_org['id']}"
        good = ModelInfo(id=model_id, provider="openai", name="Good", category="general")
        monkeypatch.setattr(model_registry, "_db_models", [good])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {model_id: good})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", {model_id})
        from lucent.db.models import ModelRepository

        await ModelRepository(db_pool).create_model(
            model_id,
            "openai",
            "Good",
            org_id=org,
        )

        resp = await wf_client.post(
            f"/api/requests/{req['id']}/tasks",
            json={
                "title": "with valid model",
                "agent_type": "code",
                "model": model_id,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["model"] == model_id

    @pytest.mark.asyncio
    async def test_invalid_models_rejected(self, wf_client, wf_repo, wf_org, db_pool, monkeypatch):
        from lucent import model_registry

        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Model R2", org_id=org)
        await _create_active_agent_definition(db_pool, wf_org["id"], "code")

        disabled = ModelInfo(
            id="disabled-model", provider="openai", name="Disabled", category="general"
        )
        monkeypatch.setattr(model_registry, "_db_models", [disabled])
        monkeypatch.setattr(model_registry, "_db_model_by_id", {"disabled-model": disabled})
        monkeypatch.setattr(model_registry, "_db_enabled_ids", set())

        resp = await wf_client.post(
            f"/api/requests/{req['id']}/tasks",
            json={
                "title": "with invalid model",
                "agent_type": "code",
                "model": "disabled-model",
            },
        )
        assert resp.status_code == 422
        assert "disabled" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_null_model_is_accepted(self, wf_client, wf_repo, wf_org, db_pool):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Model R3", org_id=org)
        await _create_active_agent_definition(db_pool, wf_org["id"], "code")

        resp = await wf_client.post(
            f"/api/requests/{req['id']}/tasks",
            json={
                "title": "without model",
                "agent_type": "code",
                "model": None,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["model"] is None

    @pytest.mark.asyncio
    async def test_unknown_model_rejected_strict(self, wf_client, wf_repo, wf_org, db_pool):
        """Unknown model ID rejected in strict mode (REST path)."""
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Model R4", org_id=org)
        await _create_active_agent_definition(db_pool, wf_org["id"], "code")

        resp = await wf_client.post(
            f"/api/requests/{req['id']}/tasks",
            json={
                "title": "with unknown model",
                "agent_type": "code",
                "model": "totally-fake-model-xyz",
            },
        )
        assert resp.status_code == 422
        assert "unknown model" in resp.json()["detail"].lower()


class TestReviewQueueVisibility:
    @pytest.mark.asyncio
    async def test_needs_review_memories_are_searchable(
        self, wf_client, wf_client_b, wf_prefix
    ):
        created = await wf_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}daemon",
                "type": "technical",
                "content": f"{wf_prefix}needs review content",
                "tags": ["needs-review"],
                "metadata": {"category": "workflow-test"},
                "shared": True,
            },
        )
        assert created.status_code == 201

        resp = await wf_client_b.post(
            "/api/search",
            json={
                "query": wf_prefix,
                "tags": ["needs-review"],
            },
        )
        assert resp.status_code == 200
        contents = [m["content"] for m in resp.json()["memories"]]
        assert any(f"{wf_prefix}needs review content" in c for c in contents)

    @pytest.mark.asyncio
    async def test_shared_memories_are_visible_to_org_members(
        self, wf_client, wf_client_b, wf_prefix
    ):
        created = await wf_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}owner",
                "type": "experience",
                "content": f"{wf_prefix}shared memory",
                "tags": ["needs-review"],
                "shared": True,
            },
        )
        assert created.status_code == 201
        memory_id = created.json()["id"]

        fetched = await wf_client_b.get(f"/api/memories/{memory_id}")
        assert fetched.status_code == 200
        assert fetched.json()["content"] == f"{wf_prefix}shared memory"

    @pytest.mark.asyncio
    async def test_daemon_auto_sharing_logic(self, wf_daemon_client, db_pool, wf_prefix):
        # The memories.shared column was retired in migration 132 and the
        # daemon no longer force-shares what it authors
        # (docs/auth-pattern-migration.md, 2026-10-01): sharing is the
        # owner's explicit choice, so a daemon memory filed with
        # shared=False stays owner-private — the org-read clearance is the
        # state, not a response field. Tags still normalize for the daemon
        # caller: prohibited tags map (pending-review → needs-review) plus
        # the auto-added daemon tag.
        resp = await wf_daemon_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}daemon",
                "type": "goal",
                "content": f"{wf_prefix}daemon generated",
                "tags": ["pending-review"],
                "shared": False,
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert "daemon" in data["tags"]
        assert "needs-review" in data["tags"]
        from lucent.db import MemoryRepository

        assert not await MemoryRepository(db_pool).is_org_shared(
            UUID(data["id"]), UUID(data["organization_id"])
        )

    @pytest.mark.asyncio
    async def test_non_shared_memories_invisible_to_other_users(
        self, wf_client, wf_client_b, wf_prefix
    ):
        created = await wf_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}private",
                "type": "experience",
                "content": f"{wf_prefix}private memory",
                "tags": ["personal"],
                "shared": False,
            },
        )
        assert created.status_code == 201
        memory_id = created.json()["id"]

        fetched = await wf_client_b.get(f"/api/memories/{memory_id}")
        assert fetched.status_code in (403, 404)


class TestRequestCreationFromAllSources:
    """Test that requests can be created from all valid sources."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["user", "cognitive", "api", "daemon", "schedule"])
    async def test_request_creation_with_valid_source(self, wf_client, source):
        resp = await wf_client.post(
            "/api/requests",
            json={"title": f"Test from {source}", "source": source},
        )
        assert resp.status_code == 200
        assert resp.json()["source"] == source
        assert resp.json()["status"] == "pending"

    @pytest.mark.asyncio
    async def test_request_creation_rejects_invalid_source(self, wf_client):
        resp = await wf_client.post(
            "/api/requests",
            json={"title": "Bad source", "source": "invalid_source"},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_request_creation_does_not_expose_priority(self, wf_client):
        resp = await wf_client.post(
            "/api/requests",
            json={"title": "Priority field is gone"},
        )
        assert resp.status_code == 200
        assert "priority" not in resp.json()


class TestRequestLifecycleStateMachine:
    """Test the full request lifecycle: pending → in_progress → completed/failed."""

    @pytest.mark.asyncio
    async def test_request_auto_transitions_to_in_progress_on_task_claim(
        self, wf_repo, wf_org
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Lifecycle R1", org_id=org)
        assert req["status"] == "pending"

        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "daemon-1", org_id=org)

        updated = await wf_repo.get_request(str(req["id"]), org)
        assert updated["status"] == "in_progress"

    @pytest.mark.asyncio
    async def test_request_auto_completes_when_all_tasks_complete(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Lifecycle R2", org_id=org)

        t1 = await _create_task(wf_repo, org, str(req["id"]), title="t1")
        t2 = await _create_task(wf_repo, org, str(req["id"]), title="t2")

        await wf_repo.claim_task(str(t1["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(t1["id"]), "result 1", org_id=org)

        # After completing one of two, request should still be in_progress
        mid = await wf_repo.get_request(str(req["id"]), org)
        assert mid["status"] == "in_progress"

        await wf_repo.claim_task(str(t2["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(t2["id"]), "result 2", org_id=org)

        final = await wf_repo.get_request(str(req["id"]), org)
        assert final["status"] == "review"

    @pytest.mark.asyncio
    async def test_request_auto_fails_when_all_tasks_terminal_with_failure(
        self, wf_repo, wf_org
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Lifecycle R3", org_id=org)

        t1 = await _create_task(wf_repo, org, str(req["id"]), title="t1")
        t2 = await _create_task(wf_repo, org, str(req["id"]), title="t2")

        await wf_repo.claim_task(str(t1["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(t1["id"]), "ok", org_id=org)

        await wf_repo.claim_task(str(t2["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(t2["id"]), "error", org_id=org)

        final = await wf_repo.get_request(str(req["id"]), org)
        assert final["status"] == "failed"

    @pytest.mark.asyncio
    async def test_planned_status_transitions_to_in_progress(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Lifecycle R4", org_id=org)
        await wf_repo.update_request_status(str(req["id"]), "planned", org_id=org)

        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        updated = await wf_repo.get_request(str(req["id"]), org)
        assert updated["status"] == "in_progress"

    @pytest.mark.asyncio
    async def test_request_status_explicit_update(self, wf_client, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Lifecycle R5", org_id=org)

        resp = await wf_client.patch(
            f"/api/requests/{req['id']}/status",
            json={"status": "planned"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "planned"


class TestSequenceOrderGating:
    """Test that sequence_order gates task dispatch correctly."""

    @pytest.mark.asyncio
    async def test_higher_sequence_blocked_until_lower_completes(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Seq R1", org_id=org)
        req_id = str(req["id"])

        t0 = await wf_repo.create_task(
            request_id=req_id, title="Phase 0", org_id=org,
            sequence_order=0, description="first",
        )
        t1 = await wf_repo.create_task(
            request_id=req_id, title="Phase 1", org_id=org,
            sequence_order=1, description="second",
        )

        # Only t0 should appear in pending since t1 is gated
        pending = await wf_repo.list_pending_tasks(org)
        pending_ids = {str(t["id"]) for t in pending["items"]}
        assert str(t0["id"]) in pending_ids
        assert str(t1["id"]) not in pending_ids

        # Complete t0 → t1 should now be pending
        await wf_repo.claim_task(str(t0["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(t0["id"]), "done", org_id=org)

        pending_after = await wf_repo.list_pending_tasks(org)
        pending_ids_after = {str(t["id"]) for t in pending_after["items"]}
        assert str(t1["id"]) in pending_ids_after

    @pytest.mark.asyncio
    async def test_same_sequence_order_tasks_dispatch_in_parallel(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Seq R2", org_id=org)
        req_id = str(req["id"])

        ta = await wf_repo.create_task(
            request_id=req_id, title="Parallel A", org_id=org,
            sequence_order=0, description="a",
        )
        tb = await wf_repo.create_task(
            request_id=req_id, title="Parallel B", org_id=org,
            sequence_order=0, description="b",
        )

        pending = await wf_repo.list_pending_tasks(org)
        pending_ids = {str(t["id"]) for t in pending["items"]}
        assert str(ta["id"]) in pending_ids
        assert str(tb["id"]) in pending_ids

    @pytest.mark.asyncio
    async def test_failed_predecessor_unblocks_successor(self, wf_repo, wf_org):
        """Failed tasks unblock subsequent sequence orders under permissive policy."""
        org = str(wf_org["id"])
        req = await wf_repo.create_request(
            title="Seq R3", org_id=org, dependency_policy="permissive",
        )
        req_id = str(req["id"])

        t0 = await wf_repo.create_task(
            request_id=req_id, title="Phase 0", org_id=org,
            sequence_order=0, description="first",
        )
        t1 = await wf_repo.create_task(
            request_id=req_id, title="Phase 1", org_id=org,
            sequence_order=1, description="second",
        )

        await wf_repo.claim_task(str(t0["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(t0["id"]), "crash", org_id=org)

        pending = await wf_repo.list_pending_tasks(org)
        pending_ids = {str(t["id"]) for t in pending["items"]}
        assert str(t1["id"]) in pending_ids


class TestTaskResultStorage:
    """Test that task results are stored and accessible."""

    @pytest.mark.asyncio
    async def test_completed_task_stores_result(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Result R1", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        completed = await wf_repo.complete_task(str(task["id"]), "task output data", org_id=org)

        assert completed["result"] == "task output data"
        assert completed["status"] == "completed"

    @pytest.mark.asyncio
    async def test_failed_task_stores_error(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Result R2", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        failed = await wf_repo.fail_task(str(task["id"]), "error details", org_id=org)

        assert failed["error"] == "error details"
        assert failed["status"] == "failed"

    @pytest.mark.asyncio
    async def test_sibling_task_results_accessible_via_list_tasks(self, wf_repo, wf_org):
        """After t0 completes, t1's agent can read t0's result via list_tasks."""
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Result R3", org_id=org)
        req_id = str(req["id"])

        t0 = await wf_repo.create_task(
            request_id=req_id, title="Phase 0", org_id=org,
            sequence_order=0, description="first",
        )
        await wf_repo.create_task(
            request_id=req_id, title="Phase 1", org_id=org,
            sequence_order=1, description="second",
        )

        await wf_repo.claim_task(str(t0["id"]), "d1", org_id=org)
        await wf_repo.complete_task(
            str(t0["id"]), '{"findings": ["issue1", "issue2"]}', org_id=org
        )

        # Agent for t1 can read completed tasks to get prior results
        completed_tasks = await wf_repo.list_tasks(req_id, status="completed", org_id=org)
        assert len(completed_tasks["items"]) == 1
        assert completed_tasks["items"][0]["result"] == '{"findings": ["issue1", "issue2"]}'

    @pytest.mark.asyncio
    async def test_request_with_tasks_includes_results(self, wf_repo, wf_org):
        """get_request_with_tasks returns task results inline."""
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Result R4", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.complete_task(str(task["id"]), "full output", org_id=org)

        full = await wf_repo.get_request_with_tasks(str(req["id"]), org)
        assert full["tasks"][0]["result"] == "full output"
        assert full["stats"]["completed"] == 1


class TestTaskReleaseAndRetry:
    """Test task release (stale recovery) and retry (failed recovery)."""

    @pytest.mark.asyncio
    async def test_release_claimed_task_returns_to_pending(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Release R1", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        released = await wf_repo.release_task(str(task["id"]), org_id=org)

        assert released["status"] == "pending"
        assert released["claimed_by"] is None
        assert released["claimed_at"] is None

    @pytest.mark.asyncio
    async def test_release_running_task_returns_to_pending(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Release R2", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.start_task(str(task["id"]), org_id=org)
        released = await wf_repo.release_task(str(task["id"]), org_id=org)

        assert released["status"] == "pending"

    @pytest.mark.asyncio
    async def test_release_pending_task_returns_none(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Release R3", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        result = await wf_repo.release_task(str(task["id"]), org_id=org)
        assert result is None

    @pytest.mark.asyncio
    async def test_retry_failed_task_returns_to_pending(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Retry R1", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(task["id"]), "first attempt failed", org_id=org)
        retried = await wf_repo.retry_task(str(task["id"]), org_id=org)

        assert retried["status"] == "pending"
        assert retried["result"] is None
        assert retried["error"] is None
        assert retried["claimed_by"] is None

    @pytest.mark.asyncio
    async def test_retry_non_failed_task_returns_none(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Retry R2", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        result = await wf_repo.retry_task(str(task["id"]), org_id=org)
        assert result is None

    @pytest.mark.asyncio
    async def test_retry_failed_request_transitions_back_to_in_progress(
        self, wf_repo, wf_org
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Retry R3", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(task["id"]), "error", org_id=org)

        failed_req = await wf_repo.get_request(str(req["id"]), org)
        assert failed_req["status"] == "failed"

        await wf_repo.retry_task(str(task["id"]), org_id=org)
        restored_req = await wf_repo.get_request(str(req["id"]), org)
        assert restored_req["status"] == "in_progress"


class TestTaskEventAuditTrail:
    """Test that task events create proper audit trails."""

    @pytest.mark.asyncio
    async def test_task_lifecycle_generates_events(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Event R1", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.start_task(str(task["id"]), org_id=org)
        await wf_repo.complete_task(str(task["id"]), "done", org_id=org)

        events = await wf_repo.list_task_events(str(task["id"]), org_id=org)
        event_types = [e["event_type"] for e in events["items"]]
        assert "created" in event_types
        assert "claimed" in event_types
        assert "running" in event_types
        assert "completed" in event_types

    @pytest.mark.asyncio
    async def test_release_and_retry_generate_events(self, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Event R2", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.release_task(str(task["id"]), org_id=org)
        await wf_repo.claim_task(str(task["id"]), "d2", org_id=org)
        await wf_repo.fail_task(str(task["id"]), "err", org_id=org)
        await wf_repo.retry_task(str(task["id"]), org_id=org)

        events = await wf_repo.list_task_events(str(task["id"]), org_id=org)
        event_types = [e["event_type"] for e in events["items"]]
        assert "released" in event_types
        assert "retried" in event_types


class TestTaskMemoryLinks:
    """Test task ↔ memory linking."""

    @pytest.mark.asyncio
    async def test_link_memory_to_task(self, wf_repo, wf_org, db_pool, wf_prefix):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Link R1", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        # Create a memory to link
        from lucent.db import MemoryRepository, UserRepository

        user_repo = UserRepository(db_pool)
        user = await user_repo.create(
            external_id=f"{wf_prefix}linker",
            provider="local",
            organization_id=wf_org["id"],
            email=f"{wf_prefix}linker@test.com",
            display_name=f"{wf_prefix}Linker",
        )
        mem_repo = MemoryRepository(db_pool)
        memory = await mem_repo.create(
            username=f"{wf_prefix}linker",
            type="technical",
            content="Phase 1 findings",
            tags=["daemon"],
            importance=7,
            user_id=user["id"],
            organization_id=wf_org["id"],
        )

        await wf_repo.link_memory(str(task["id"]), str(memory["id"]), "created", org_id=org)
        links = await wf_repo.list_task_memories(str(task["id"]), org_id=org)

        assert len(links["items"]) == 1
        assert str(links["items"][0]["memory_id"]) == str(memory["id"])
        assert links["items"][0]["relation"] == "created"

    @pytest.mark.asyncio
    async def test_memory_links_appear_in_request_details(
        self, wf_repo, wf_org, db_pool, wf_prefix
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="Link R2", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))

        from lucent.db import MemoryRepository, UserRepository

        user_repo = UserRepository(db_pool)
        user = await user_repo.create(
            external_id=f"{wf_prefix}linker2",
            provider="local",
            organization_id=wf_org["id"],
            email=f"{wf_prefix}linker2@test.com",
            display_name=f"{wf_prefix}Linker2",
        )
        mem_repo = MemoryRepository(db_pool)
        memory = await mem_repo.create(
            username=f"{wf_prefix}linker2",
            type="experience",
            content="Linked outcome",
            tags=["daemon"],
            importance=5,
            user_id=user["id"],
            organization_id=wf_org["id"],
        )

        await wf_repo.link_memory(str(task["id"]), str(memory["id"]), "created", org_id=org)

        full = await wf_repo.get_request_with_tasks(str(req["id"]), org)
        assert len(full["tasks"][0]["memories"]) == 1


class TestDaemonTagEnforcementViaAPI:
    """Test tag normalization and daemon auto-tagging through the API."""

    @pytest.mark.asyncio
    async def test_prohibited_tags_replaced_via_api(self, wf_client, wf_prefix):
        resp = await wf_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}user",
                "type": "experience",
                "content": f"{wf_prefix}testing prohibited tags",
                "tags": ["awaiting-approval", "from-daemon"],
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert "awaiting-approval" not in data["tags"]
        assert "from-daemon" not in data["tags"]
        assert "needs-review" in data["tags"]
        assert "daemon" in data["tags"]

    @pytest.mark.asyncio
    async def test_daemon_caller_gets_daemon_tag_auto_added(self, wf_daemon_client, wf_prefix):
        resp = await wf_daemon_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}daemon",
                "type": "experience",
                "content": f"{wf_prefix}no explicit daemon tag",
                "tags": ["custom-tag"],
            },
        )
        assert resp.status_code == 201
        assert "daemon" in resp.json()["tags"]
        assert "custom-tag" in resp.json()["tags"]

    @pytest.mark.asyncio
    async def test_daemon_caller_always_shared(
        self, wf_daemon_client, wf_daemon_user, db_pool, wf_org, wf_prefix
    ):
        # Retired semantics (migration 132 + the 2026-10-01 owner contract,
        # docs/auth-pattern-migration.md): the daemon no longer force-shares
        # what it authors. A daemon key's write attributes to the org's first
        # owner and stays owner-private until the owner shares it; the daemon
        # key itself files a ('read','user') clearance on what it authored so
        # its own org_shared_only searches still reach its artifacts.
        from lucent.db import MemoryRepository

        owner = await UserRepository(db_pool).create(
            external_id=f"{wf_prefix}owner",
            provider="local",
            organization_id=wf_org["id"],
            email=f"{wf_prefix}owner@test.com",
            display_name=f"{wf_prefix}Owner",
            role="owner",
        )
        resp = await wf_daemon_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}daemon",
                "type": "experience",
                "content": f"{wf_prefix}should be shared",
                "tags": [],
                "shared": False,
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert UUID(data["user_id"]) == owner["id"]
        assert "daemon" in data["tags"]
        memory_id = UUID(data["id"])
        assert not await MemoryRepository(db_pool).is_org_shared(memory_id, wf_org["id"])
        async with db_pool.acquire() as conn:
            daemon_reader = await conn.fetchval(
                """SELECT 1 FROM auth_clearances c
                   JOIN memories m ON c.auth_id = m.auth_id
                   WHERE m.id = $1 AND c.role = 'read'
                     AND c.principal_type = 'user' AND c.principal_id = $2""",
                memory_id,
                str(wf_daemon_user["id"]),
            )
        assert daemon_reader is not None

    @pytest.mark.asyncio
    async def test_non_daemon_caller_respects_shared_flag(
        self, wf_client, db_pool, wf_user, wf_prefix
    ):
        resp = await wf_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}user",
                "type": "experience",
                "content": f"{wf_prefix}should be private",
                "tags": [],
                "shared": False,
            },
        )
        assert resp.status_code == 201
        # The response no longer carries shared (column retired in 132);
        # the org clearance is the state.
        from lucent.db import MemoryRepository

        assert not await MemoryRepository(db_pool).is_org_shared(
            UUID(resp.json()["id"]), wf_user["organization_id"]
        )


class TestFeedbackProcessing:
    """Test feedback approval/rejection updates tags correctly."""

    @pytest.mark.asyncio
    async def test_daemon_feedback_memory_retains_review_tag(
        self, wf_daemon_client, wf_prefix
    ):
        created = await wf_daemon_client.post(
            "/api/memories",
            json={
                "username": f"{wf_prefix}daemon",
                "type": "technical",
                "content": f"{wf_prefix}audit findings",
                "tags": ["needs-review"],
                "metadata": {"category": "audit"},
            },
        )
        assert created.status_code == 201
        tags = created.json()["tags"]
        assert "needs-review" in tags

    @pytest.mark.asyncio
    async def test_task_completion_via_api_stores_result(
        self, wf_client, wf_repo, wf_org
    ):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="API Complete", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        resp = await wf_client.post(
            f"/api/requests/tasks/{task['id']}/complete",
            json={"result": '{"key": "value"}'},
        )
        assert resp.status_code == 200
        assert resp.json()["result"] == '{"key": "value"}'

    @pytest.mark.asyncio
    async def test_task_release_via_api(self, wf_client, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="API Release", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)

        resp = await wf_client.post(f"/api/requests/tasks/{task['id']}/release")
        assert resp.status_code == 200
        assert resp.json()["status"] == "pending"

    @pytest.mark.asyncio
    async def test_task_retry_via_api(self, wf_client, wf_repo, wf_org):
        org = str(wf_org["id"])
        req = await wf_repo.create_request(title="API Retry", org_id=org)
        task = await _create_task(wf_repo, org, str(req["id"]))
        await wf_repo.claim_task(str(task["id"]), "d1", org_id=org)
        await wf_repo.fail_task(str(task["id"]), "boom", org_id=org)

        resp = await wf_client.post(f"/api/requests/tasks/{task['id']}/retry")
        assert resp.status_code == 200
        assert resp.json()["status"] == "pending"


class TestWakeSignal:
    """Test pg_notify fires on every request creation source."""

    @pytest.mark.asyncio
    async def test_request_insert_trigger_exists(self, db_pool):
        """Verify the request_created_notify trigger is installed."""
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT tgname FROM pg_trigger
                   WHERE tgname = 'request_created_notify'"""
            )
        assert row is not None, "request_created_notify trigger should exist"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source", ["user", "api", "cognitive", "schedule", "daemon"]
    )
    async def test_pg_notify_fires_for_every_request_source(
        self, db_pool, wf_org, source
    ):
        """Every request source emits an actionable request_ready payload."""
        org = str(wf_org["id"])
        repo = RequestRepository(db_pool)
        notifications = asyncio.Queue()

        def on_notify(connection, pid, channel, payload):
            notifications.put_nowait(json.loads(payload))

        async with db_pool.acquire() as listener_conn:
            await listener_conn.add_listener("request_ready", on_notify)
            try:
                request = await repo.create_request(
                    title=f"Notify test: {source}",
                    org_id=org,
                    source=source,
                )
                payload = await asyncio.wait_for(notifications.get(), timeout=1)
            finally:
                await listener_conn.remove_listener("request_ready", on_notify)

        assert payload["request_id"] == str(request["id"])
        assert payload["organization_id"] == org
        assert payload["source"] == source
