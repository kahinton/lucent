"""Tests for user-owned file storage and request artifact integration."""

import json
import re
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pydantic
import pytest
import pytest_asyncio
from httpx import ASGITransport
from mcp.server import MCPServer as FastMCP

from lucent.api.app import create_app
from lucent.api.deps import CurrentUser, get_current_user
from lucent.api.models import safe_media_type
from lucent.api.routers.files import UserFileCreate
from lucent.auth import set_current_user
from lucent.auth_providers import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, create_session
from lucent.db import MemoryRepository, OrganizationRepository, UserRepository
from lucent.db.files import (
    FILES_PAGE_SIZE,
    MAX_BULK_ARCHIVE_FILES,
    UserFileRepository,
)
from lucent.db.llm_sessions import LLMSessionRepository
from lucent.db.requests import RequestRepository
from lucent.llm.context import clear_llm_context, set_llm_context
from lucent.storage.providers import (
    FileStorageRegistry,
    LocalFileStorageProvider,
    reset_file_storage_registry,
)
from lucent.storage.service import UserFileService
from lucent.tools.requests import register_request_tools


@pytest.fixture(autouse=True)
def _fresh_process_storage_registry():
    """Keep env-path-sensitive API/MCP tests isolated from the process cache."""
    reset_file_storage_registry()
    yield
    reset_file_storage_registry()


def test_file_detail_template_embeds_svg_preview_as_an_image():
    template = Path("src/lucent/web/templates/file_detail.html").read_text()

    assert "file.mime_type == 'image/svg+xml'" in template
    assert 'src="/files/{{ file.id }}/content"' in template
    assert 'alt="Preview of {{ file.display_name }}"' in template


@pytest.mark.parametrize(
    "mime_type",
    [
        "text/plain\r\nX-Evil: 1",
        "text/plain\nX-Evil: 1",
        "text/plain\rX-Evil: 1",
        "text/plain\x00",
        "text/plain\x1b[31m",
        "text plain",
        "text/plain; charset=utf-8",
        "textplain",
        "text/",
        "/plain",
        "text plain/plain",
    ],
)
def test_user_file_create_rejects_invalid_mime_types(mime_type):
    with pytest.raises(pydantic.ValidationError):
        UserFileCreate(filename="note.txt", content="hello", mime_type=mime_type)


def test_user_file_create_accepts_and_normalises_valid_mime_types():
    assert (
        UserFileCreate(
            filename="note.txt", content="hello", mime_type=" Text/Plain "
        ).mime_type
        == "text/plain"
    )
    assert (
        UserFileCreate(
            filename="image.svg", content="<svg/>", mime_type="image/svg+xml"
        ).mime_type
        == "image/svg+xml"
    )
    # Absent/empty means "infer from filename" (the service treats it that way).
    assert UserFileCreate(filename="note.txt", content="hello").mime_type is None
    assert (
        UserFileCreate(filename="note.txt", content="hello", mime_type="").mime_type
        is None
    )


def test_safe_media_type_never_returns_a_header_splitting_value():
    assert safe_media_type("text/plain\r\nX-Evil: 1") == "application/octet-stream"
    assert safe_media_type("not a mime type") == "application/octet-stream"
    assert safe_media_type(None) == "application/octet-stream"
    assert safe_media_type("IMAGE/SVG+XML") == "image/svg+xml"


def _service(db_pool, tmp_path) -> UserFileService:
    registry = FileStorageRegistry([LocalFileStorageProvider(tmp_path)])
    return UserFileService(db_pool, registry)


@pytest_asyncio.fixture(autouse=True)
async def cleanup_user_file_requests(db_pool, test_organization):
    yield
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM requests WHERE organization_id = $1",
            test_organization["id"],
        )


async def _call(mcp: FastMCP, tool_name: str, args: dict | None = None):
    import json

    result = await mcp._tool_manager.call_tool(tool_name, args or {}, None)
    return json.loads(result)


@pytest.mark.asyncio
async def test_user_file_content_is_private_to_its_owner(
    db_pool, test_user, test_organization, clean_test_data, tmp_path
):
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}file-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}file-other@test.com",
        display_name="Other file user",
    )
    service = _service(db_pool, tmp_path)

    created = await service.create(
        org_id=str(test_organization["id"]),
        user_id=str(test_user["id"]),
        created_by=str(test_user["id"]),
        filename="research notes.md",
        content=b"# Private notes\n",
    )

    owned = await service.read_owned(
        str(created["id"]), str(test_organization["id"]), str(test_user["id"])
    )
    assert owned is not None
    assert owned[1] == b"# Private notes\n"
    # Provider-internal keys never appear in metadata responses.
    assert "storage_key" not in created
    assert created["content_url"] == f"/files/{created['id']}/content"

    denied = await service.read_owned(
        str(created["id"]), str(test_organization["id"]), str(other_user["id"])
    )
    assert denied is None
    other_files = await service.repository.list_owned(
        str(test_organization["id"]), str(other_user["id"])
    )
    assert other_files["items"] == []


@pytest.mark.asyncio
async def test_task_file_becomes_request_output(db_pool, test_user, tmp_path):
    request_repo = RequestRepository(db_pool)
    request = await request_repo.create_request(
        title=f"File output {uuid4()}",
        description="Create a durable report",
        source="user",
        created_by=str(test_user["id"]),
        org_id=str(test_user["organization_id"]),
    )
    task = await request_repo.create_task(
        request_id=str(request["id"]),
        title="Write report",
        org_id=str(test_user["organization_id"]),
        requesting_user_id=str(test_user["id"]),
    )

    created = await _service(db_pool, tmp_path).create(
        org_id=str(test_user["organization_id"]),
        user_id=str(test_user["id"]),
        created_by=str(test_user["id"]),
        task_id=str(task["id"]),
        filename="report.md",
        display_name="Final report",
        content=b"# Final report\n",
        is_primary=True,
    )

    detail = await request_repo.get_request_with_tasks(
        str(request["id"]), str(test_user["organization_id"])
    )
    assert detail is not None
    assert detail["outputs"][0]["output_type"] == "file"
    assert detail["outputs"][0]["url"] == created["url"]
    assert detail["outputs"][0]["metadata"]["user_file_id"] == str(created["id"])
    revisions = await _service(db_pool, tmp_path).repository.list_revisions_owned(
        str(created["id"]),
        str(test_user["organization_id"]),
        str(test_user["id"]),
    )
    assert revisions[0]["task_id"] == task["id"]
    assert revisions[0]["context_url"] == f"/activity/{request['id']}#task-{task['id']}"


@pytest.mark.asyncio
async def test_file_revisions_keep_content_and_chat_provenance(
    db_pool, test_user, test_organization, clean_test_data, tmp_path
):
    sessions = LLMSessionRepository(db_pool)
    origin = await sessions.create_session(
        org_id=str(test_user["organization_id"]),
        user_id=str(test_user["id"]),
        kind="chat",
        title="Draft the report",
    )
    editor = await sessions.create_session(
        org_id=str(test_user["organization_id"]),
        user_id=str(test_user["id"]),
        kind="chat",
        title="Revise the report",
    )
    service = _service(db_pool, tmp_path)
    created = await service.create(
        org_id=str(test_user["organization_id"]),
        user_id=str(test_user["id"]),
        created_by=str(test_user["id"]),
        session_id=str(origin["id"]),
        filename="tracked.md",
        content=b"# First draft\n",
    )
    updated = await service.update(
        file_id=str(created["id"]),
        org_id=str(test_user["organization_id"]),
        user_id=str(test_user["id"]),
        edited_by=str(test_user["id"]),
        session_id=str(editor["id"]),
        content=b"# Revised draft\n",
        change_summary="Clarified the conclusion",
    )

    revisions = await service.repository.list_revisions_owned(
        str(created["id"]),
        str(test_user["organization_id"]),
        str(test_user["id"]),
    )
    assert updated["current_revision"] == 2
    assert [revision["revision_number"] for revision in revisions] == [2, 1]
    assert revisions[0]["session_title"] == "Revise the report"
    assert revisions[0]["context_url"] == f"/chat/{editor['id']}"
    assert revisions[1]["session_title"] == "Draft the report"
    assert revisions[1]["context_url"] == f"/chat/{origin['id']}"

    first = await service.read_revision_owned(
        str(created["id"]), 1, str(test_user["organization_id"]), str(test_user["id"])
    )
    second = await service.read_revision_owned(
        str(created["id"]), 2, str(test_user["organization_id"]), str(test_user["id"])
    )
    assert first and first[1] == b"# First draft\n"
    assert second and second[1] == b"# Revised draft\n"

    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}revision-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}revision-other@test.com",
        display_name="Other revision user",
    )
    assert await service.read_revision_owned(
        str(created["id"]),
        1,
        str(test_organization["id"]),
        str(other_user["id"]),
    ) is None


@pytest.mark.asyncio
async def test_user_file_operations_accept_an_exact_owned_filename(
    db_pool, test_user, test_organization, tmp_path
):
    service = _service(db_pool, tmp_path)
    created = await service.create(
        org_id=str(test_organization["id"]),
        user_id=str(test_user["id"]),
        created_by=str(test_user["id"]),
        filename="named-report.md",
        content=b"# Initial\n",
    )

    updated = await service.update(
        file_id="named-report.md",
        org_id=str(test_organization["id"]),
        user_id=str(test_user["id"]),
        edited_by=str(test_user["id"]),
        content=b"# Revised\n",
    )
    read = await service.read_owned(
        "named-report.md", str(test_organization["id"]), str(test_user["id"])
    )
    revision = await service.read_revision_owned(
        "named-report.md", 1, str(test_organization["id"]), str(test_user["id"])
    )

    assert updated["id"] == created["id"]
    assert updated["current_revision"] == 2
    assert read and read[1] == b"# Revised\n"
    assert revision and revision[1] == b"# Initial\n"


@pytest.mark.asyncio
async def test_user_file_filename_reference_rejects_ambiguity(
    db_pool, test_user, test_organization, tmp_path
):
    service = _service(db_pool, tmp_path)
    for content in (b"# First\n", b"# Second\n"):
        await service.create(
            org_id=str(test_organization["id"]),
            user_id=str(test_user["id"]),
            created_by=str(test_user["id"]),
            filename="duplicate.md",
            content=content,
        )

    with pytest.raises(ValueError, match="Multiple owned files"):
        await service.read_owned(
            "duplicate.md", str(test_organization["id"]), str(test_user["id"])
        )


@pytest.mark.asyncio
async def test_unseen_file_count_tracks_only_the_owner_latest_revision(
    db_pool, test_user, test_organization, clean_test_data, tmp_path
):
    service = _service(db_pool, tmp_path)
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}file-view-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}file-view-other@test.com",
        display_name="Other file viewer",
    )
    created = await service.create(
        org_id=str(test_organization["id"]),
        user_id=str(test_user["id"]),
        created_by=str(test_user["id"]),
        filename="unseen.md",
        content=b"# First version\n",
    )

    repository = service.repository
    assert await repository.count_unseen_current_revisions(
        str(test_organization["id"]), str(test_user["id"])
    ) == 1
    assert await repository.count_unseen_current_revisions(
        str(test_organization["id"]), str(other_user["id"])
    ) == 0
    assert await repository.mark_current_revision_viewed_owned(
        str(created["id"]), str(test_organization["id"]), str(other_user["id"])
    ) is False
    assert await repository.mark_current_revision_viewed_owned(
        str(created["id"]), str(test_organization["id"]), str(test_user["id"])
    ) is True
    assert await repository.count_unseen_current_revisions(
        str(test_organization["id"]), str(test_user["id"])
    ) == 0

    await service.update(
        file_id=str(created["id"]),
        org_id=str(test_organization["id"]),
        user_id=str(test_user["id"]),
        edited_by=str(test_user["id"]),
        content=b"# Second version\n",
    )

    listed = await repository.list_owned(
        str(test_organization["id"]), str(test_user["id"])
    )
    assert listed["unseen_count"] == 1
    assert listed["items"][0]["has_unseen_revision"] is True


@pytest.mark.asyncio
async def test_local_provider_rejects_parent_traversal(tmp_path):
    provider = LocalFileStorageProvider(tmp_path)

    with pytest.raises(ValueError, match="Invalid storage key"):
        await provider.put("../outside", b"blocked")


@pytest.mark.asyncio
async def test_file_api_returns_404_to_another_user(
    db_pool,
    test_user,
    test_organization,
    clean_test_data,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}api-file-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}api-file-other@test.com",
        display_name="Other API file user",
    )
    app = create_app()

    def current(user):
        return CurrentUser(
            id=user["id"],
            organization_id=user["organization_id"],
            role="member",
            email=user.get("email"),
            display_name=user.get("display_name"),
            auth_method="api_key",
        )

    app.dependency_overrides[get_current_user] = lambda: current(test_user)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/files",
            json={"filename": "api.md", "content": "# API file\n"},
        )
        assert response.status_code == 200
        file_id = response.json()["id"]

        content = await client.get(f"/api/files/{file_id}/content")
        assert content.status_code == 200
        assert content.text == "# API file\n"
        assert content.headers["content-security-policy"] == "sandbox; default-src 'none'"

        filename_content = await client.get("/api/files/api.md/content")
        assert filename_content.status_code == 200
        assert filename_content.text == "# API file\n"

        update = await client.patch(
            "/api/files/api.md",
            json={
                "content": "# Updated API file\n",
                "change_summary": "Updated through the API",
            },
        )
        assert update.status_code == 200
        assert update.json()["current_revision"] == 2
        history = await client.get("/api/files/api.md/revisions")
        assert history.status_code == 200
        assert [item["revision_number"] for item in history.json()["items"]] == [2, 1]
        original = await client.get("/api/files/api.md/revisions/1/content")
        assert original.status_code == 200
        assert original.content == b"# API file\n"

        duplicate = await client.post(
            "/api/files",
            json={"filename": "api.md", "content": "# Another API file\n"},
        )
        assert duplicate.status_code == 200
        ambiguous = await client.patch(
            "/api/files/api.md",
            json={"content": "# Should not update\n"},
        )
        assert ambiguous.status_code == 409
        assert "Multiple owned files" in ambiguous.json()["detail"]

        app.dependency_overrides[get_current_user] = lambda: current(other_user)
        assert (await client.get(f"/api/files/{file_id}")).status_code == 404
        assert (await client.get(f"/api/files/{file_id}/content")).status_code == 404
        assert (await client.get(f"/api/files/{file_id}/revisions")).status_code == 404
        assert (
            await client.get(f"/api/files/{file_id}/revisions/1/content")
        ).status_code == 404
        listed = await client.get("/api/files")
        assert listed.status_code == 200
        assert listed.json()["items"] == []

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_file_api_rejects_crlf_mime_type_and_sanitises_stored_values(
    db_pool, test_user, tmp_path, monkeypatch
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id=test_user["id"],
        organization_id=test_user["organization_id"],
        role="member",
        email=test_user.get("email"),
        display_name=test_user.get("display_name"),
        auth_method="api_key",
    )

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        rejected = await client.post(
            "/api/files",
            json={
                "filename": "evil.txt",
                "content": "hello",
                "mime_type": "text/plain\r\nX-Evil: 1",
            },
        )
        assert rejected.status_code == 422
        assert "mime_type" in rejected.text

        accepted = await client.post(
            "/api/files",
            json={
                "filename": "ok.txt",
                "content": "hello",
                "mime_type": "text/plain",
            },
        )
        assert accepted.status_code == 200
        file_id = accepted.json()["id"]

        # Simulate a row written before validation existed (or via a path that
        # bypasses the API): the download must still never emit the raw value.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_files SET mime_type = $1 WHERE id = $2",
                "text/plain\r\nX-Evil: 1",
                file_id,
            )

        content = await client.get(f"/api/files/{file_id}/content")
        assert content.status_code == 200
        assert content.headers["content-type"] == "application/octet-stream"
        assert "x-evil" not in content.headers

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_file_mcp_tools_store_edit_and_recall(
    db_pool, test_user, tmp_path, monkeypatch
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    mcp = FastMCP("test-user-files")
    register_request_tools(mcp)
    session = await LLMSessionRepository(db_pool).create_session(
        org_id=str(test_user["organization_id"]),
        user_id=str(test_user["id"]),
        kind="chat",
        title="MCP file conversation",
    )
    set_current_user(
        {
            "id": test_user["id"],
            "organization_id": test_user["organization_id"],
            "role": "member",
        }
    )
    set_llm_context(session_id=str(session["id"]))
    try:
        created = await _call(
            mcp,
            "store_user_file",
            {"filename": "mcp.md", "content": "# MCP file\n"},
        )
        edited = await _call(
            mcp,
            "edit_user_file",
            {
                "file_id": "mcp.md",
                "content": "# Revised MCP file\n",
                "change_summary": "Expanded the report",
            },
        )
        listed = await _call(mcp, "list_user_files")
        recalled = await _call(mcp, "read_user_file", {"file_id": "mcp.md"})
    finally:
        clear_llm_context()
        set_current_user(None)

    assert listed["total_count"] == 1
    assert listed["items"][0]["id"] == created["id"]
    assert edited["current_revision"] == 2
    assert recalled["content"] == "# Revised MCP file\n"
    assert len(recalled["file"]["revisions"]) == 2
    assert recalled["file"]["revisions"][0]["session_id"] == str(session["id"])


def _register_file_mcp(name: str = "test-project-assignment") -> FastMCP:
    mcp = FastMCP(name)
    register_request_tools(mcp)
    return mcp


async def _create_project(db_pool, user, name: str):
    from lucent.db.projects import ProjectRepository

    return await ProjectRepository(db_pool).create(
        org_id=str(user["organization_id"]),
        user_id=str(user["id"]),
        name=name,
    )


def _auth_as(user) -> None:
    set_current_user(
        {
            "id": user["id"],
            "organization_id": user["organization_id"],
            "role": "member",
        }
    )


@pytest.mark.asyncio
async def test_file_mcp_project_assignment_assign_list_and_clear(
    db_pool, test_user, tmp_path, monkeypatch
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    mcp = _register_file_mcp()
    project = await _create_project(db_pool, test_user, "Research")
    _auth_as(test_user)
    try:
        created = await _call(
            mcp,
            "store_user_file",
            {"filename": "notes.md", "content": "# Notes\n"},
        )
        projects = await _call(mcp, "list_projects")
        assigned = await _call(
            mcp,
            "set_file_project",
            {"file_id": "notes.md", "project_id": str(project["id"])},
        )
        filed = await _call(mcp, "list_user_files")
        cleared = await _call(
            mcp, "set_file_project", {"file_id": "notes.md", "project_id": ""}
        )
        unfiled = await _call(mcp, "list_user_files")
    finally:
        set_current_user(None)

    assert projects["total_count"] == 1
    assert projects["items"][0]["id"] == str(project["id"])
    assert projects["items"][0]["name"] == "Research"
    assert assigned["id"] == created["id"]
    assert assigned["project_id"] == str(project["id"])
    assert filed["items"][0]["project_id"] == str(project["id"])
    assert cleared["project_id"] is None
    assert unfiled["items"][0]["project_id"] is None


@pytest.mark.asyncio
async def test_set_file_project_rejects_unknown_project_and_leaves_file_unfiled(
    db_pool, test_user, tmp_path, monkeypatch
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    mcp = _register_file_mcp("test-project-unknown")
    _auth_as(test_user)
    try:
        await _call(
            mcp, "store_user_file", {"filename": "notes.md", "content": "# Notes\n"}
        )
        result = await _call(
            mcp,
            "set_file_project",
            {"file_id": "notes.md", "project_id": str(uuid4())},
        )
        listed = await _call(mcp, "list_user_files")
    finally:
        set_current_user(None)

    assert result == {"error": "Project not found"}
    assert listed["items"][0]["project_id"] is None


@pytest.mark.asyncio
async def test_set_file_project_fails_closed_for_other_users_and_other_orgs(
    db_pool, test_user, test_organization, clean_test_data, tmp_path, monkeypatch
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    mcp = _register_file_mcp("test-project-scope")
    from lucent.db import OrganizationRepository

    # Same organization, different owner.
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}project-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}project-other-user@test.com",
    )
    other_project = await _create_project(db_pool, other_user, "Other user project")
    foreign_file = await UserFileService(db_pool).create(
        org_id=str(other_user["organization_id"]),
        user_id=str(other_user["id"]),
        created_by=str(other_user["id"]),
        filename="foreign.md",
        content=b"# Foreign\n",
    )

    # Different organization entirely.
    other_org = await OrganizationRepository(db_pool).create(
        name=f"{clean_test_data}project-other-org"
    )
    cross_org_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}project-cross-org-user",
        provider="local",
        organization_id=other_org["id"],
        email=f"{clean_test_data}project-cross-org-user@test.com",
    )
    cross_org_project = await _create_project(
        db_pool, cross_org_user, "Foreign org project"
    )

    _auth_as(test_user)
    try:
        await _call(
            mcp, "store_user_file", {"filename": "mine.md", "content": "# Mine\n"}
        )
        against_other_user = await _call(
            mcp,
            "set_file_project",
            {"file_id": "mine.md", "project_id": str(other_project["id"])},
        )
        against_other_org = await _call(
            mcp,
            "set_file_project",
            {"file_id": "mine.md", "project_id": str(cross_org_project["id"])},
        )
        foreign = await _call(
            mcp,
            "set_file_project",
            {"file_id": str(foreign_file["id"]), "project_id": ""},
        )
        listed = await _call(mcp, "list_user_files")
    finally:
        set_current_user(None)

    assert against_other_user == {"error": "Project not found"}
    assert against_other_org == {"error": "Project not found"}
    assert foreign == {"error": "File not found"}
    assert listed["total_count"] == 1
    assert listed["items"][0]["project_id"] is None


@pytest.mark.asyncio
async def test_project_tools_fail_closed_without_user_or_org_scope():
    mcp = _register_file_mcp("test-project-no-scope")
    calls = [
        ("list_projects", {}),
        ("get_project", {"project_id": str(uuid4())}),
        ("create_project", {"name": "Scoped"}),
        ("update_project", {"project_id": str(uuid4()), "name": "Renamed"}),
        ("list_project_memories", {"project_id": str(uuid4())}),
        ("set_file_project", {"file_id": "x"}),
        ("set_memory_project", {"memory_id": str(uuid4())}),
    ]
    try:
        set_current_user(None)
        for name, args in calls:
            assert await _call(mcp, name, args) == {
                "error": "Authentication required"
            }

        set_current_user({"id": uuid4(), "organization_id": None, "role": "member"})
        for name, args in calls:
            assert await _call(mcp, name, args) == {
                "error": "No organization context"
            }
    finally:
        set_current_user(None)


@pytest.mark.asyncio
async def test_project_mcp_create_update_and_get_round_trip(db_pool, test_user):
    mcp = _register_file_mcp("test-project-crud")
    _auth_as(test_user)
    try:
        created = await _call(
            mcp,
            "create_project",
            {"name": "  Research  ", "instructions": "Cite sources."},
        )
        detail = await _call(mcp, "get_project", {"project_id": created["id"]})
        renamed = await _call(
            mcp,
            "update_project",
            {"project_id": created["id"], "name": "Deep Research"},
        )
        instructed = await _call(
            mcp,
            "update_project",
            {"project_id": created["id"], "instructions": "Be precise."},
        )
        listed = await _call(mcp, "list_projects")
    finally:
        set_current_user(None)

    assert created["name"] == "Research"
    assert created["instructions"] == "Cite sources."
    assert detail["id"] == created["id"]
    assert detail["session_count"] == 0
    assert detail["file_count"] == 0
    assert renamed["name"] == "Deep Research"
    assert renamed["instructions"] == "Cite sources."
    assert instructed["name"] == "Deep Research"
    assert instructed["instructions"] == "Be precise."
    assert listed["total_count"] == 1
    assert listed["items"][0]["id"] == created["id"]


@pytest.mark.asyncio
async def test_project_tools_reject_blank_names_and_empty_updates(db_pool, test_user):
    mcp = _register_file_mcp("test-project-blank-name")
    _auth_as(test_user)
    try:
        created = await _call(mcp, "create_project", {"name": "Valid"})
        blank_create = await _call(mcp, "create_project", {"name": "   "})
        blank_update = await _call(
            mcp,
            "update_project",
            {"project_id": created["id"], "name": "  "},
        )
        nothing = await _call(mcp, "update_project", {"project_id": created["id"]})
    finally:
        set_current_user(None)

    assert blank_create == {"error": "Project name is required"}
    assert blank_update == {"error": "Project name cannot be empty"}
    assert nothing == {
        "error": "Nothing to update: provide name and/or instructions"
    }


async def _create_memory(db_pool, user, content: str):
    return await MemoryRepository(db_pool).create(
        username="project-mcp-test",
        type="experience",
        content=content,
        tags=["project-mcp-test"],
        importance=4,
        user_id=user["id"],
        organization_id=user["organization_id"],
    )


@pytest.mark.asyncio
async def test_memory_mcp_project_assignment_assign_list_and_clear(
    db_pool, test_user
):
    mcp = _register_file_mcp("test-memory-project")
    project = await _create_project(db_pool, test_user, "Memory project")
    memory = await _create_memory(
        db_pool, test_user, "# Filed experience\n\nA durable note for filing."
    )
    _auth_as(test_user)
    try:
        assigned = await _call(
            mcp,
            "set_memory_project",
            {"memory_id": str(memory["id"]), "project_id": str(project["id"])},
        )
        listed = await _call(
            mcp, "list_project_memories", {"project_id": str(project["id"])}
        )
        cleared = await _call(
            mcp,
            "set_memory_project",
            {"memory_id": str(memory["id"]), "project_id": ""},
        )
        after = await _call(
            mcp, "list_project_memories", {"project_id": str(project["id"])}
        )
    finally:
        set_current_user(None)

    assert assigned == {
        "memory_id": str(memory["id"]),
        "project_id": str(project["id"]),
        "moved": 1,
    }
    assert listed["total_count"] == 1
    assert listed["items"][0]["id"] == str(memory["id"])
    assert cleared == {
        "memory_id": str(memory["id"]),
        "project_id": None,
        "moved": 1,
    }
    assert after["total_count"] == 0


@pytest.mark.asyncio
async def test_set_memory_project_rejects_unknown_project_and_leaves_memory_unfiled(
    db_pool, test_user
):
    mcp = _register_file_mcp("test-memory-project-unknown")
    project = await _create_project(db_pool, test_user, "Known project")
    memory = await _create_memory(
        db_pool, test_user, "# Unfiled experience\n\nShould stay unfiled."
    )
    _auth_as(test_user)
    try:
        result = await _call(
            mcp,
            "set_memory_project",
            {"memory_id": str(memory["id"]), "project_id": str(uuid4())},
        )
        listed = await _call(
            mcp, "list_project_memories", {"project_id": str(project["id"])}
        )
    finally:
        set_current_user(None)

    assert result == {"error": "Project not found"}
    assert listed["total_count"] == 0


@pytest.mark.asyncio
async def test_project_and_memory_tools_fail_closed_for_other_users_and_orgs(
    db_pool, test_user, test_organization, clean_test_data
):
    mcp = _register_file_mcp("test-project-memory-scope")
    from lucent.db import OrganizationRepository

    # Same organization, different owner.
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}project-memory-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}project-memory-other-user@test.com",
    )
    other_project = await _create_project(db_pool, other_user, "Other user project")
    other_memory = await _create_memory(
        db_pool, other_user, "# Other user's experience\n\nPrivate note."
    )

    # Different organization entirely.
    other_org = await OrganizationRepository(db_pool).create(
        name=f"{clean_test_data}project-memory-other-org"
    )
    cross_org_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}project-memory-cross-org-user",
        provider="local",
        organization_id=other_org["id"],
        email=f"{clean_test_data}project-memory-cross-org-user@test.com",
    )
    cross_org_project = await _create_project(
        db_pool, cross_org_user, "Foreign org project"
    )

    own_project = await _create_project(db_pool, test_user, "My project")
    own_memory = await _create_memory(
        db_pool, test_user, "# My experience\n\nMy own note."
    )

    _auth_as(test_user)
    try:
        foreign_memory = await _call(
            mcp,
            "set_memory_project",
            {
                "memory_id": str(other_memory["id"]),
                "project_id": str(own_project["id"]),
            },
        )
        against_other_user = await _call(
            mcp,
            "set_memory_project",
            {
                "memory_id": str(own_memory["id"]),
                "project_id": str(other_project["id"]),
            },
        )
        against_other_org = await _call(
            mcp,
            "set_memory_project",
            {
                "memory_id": str(own_memory["id"]),
                "project_id": str(cross_org_project["id"]),
            },
        )
        get_other_user = await _call(
            mcp, "get_project", {"project_id": str(other_project["id"])}
        )
        get_other_org = await _call(
            mcp, "get_project", {"project_id": str(cross_org_project["id"])}
        )
        update_other_user = await _call(
            mcp,
            "update_project",
            {"project_id": str(other_project["id"]), "name": "Hijacked"},
        )
        list_other_user = await _call(
            mcp,
            "list_project_memories",
            {"project_id": str(other_project["id"])},
        )
        own_listing = await _call(
            mcp, "list_project_memories", {"project_id": str(own_project["id"])}
        )
        own_projects = await _call(mcp, "list_projects")
    finally:
        set_current_user(None)

    assert foreign_memory == {"error": "Memory not found"}
    assert against_other_user == {"error": "Project not found"}
    assert against_other_org == {"error": "Project not found"}
    assert get_other_user == {"error": "Project not found"}
    assert get_other_org == {"error": "Project not found"}
    assert update_other_user == {"error": "Project not found"}
    assert list_other_user == {"error": "Project not found"}
    assert own_listing["total_count"] == 0
    assert own_projects["total_count"] == 1
    assert own_projects["items"][0]["id"] == str(own_project["id"])


@pytest.mark.asyncio
async def test_set_memory_project_rejects_malformed_memory_id(db_pool, test_user):
    mcp = _register_file_mcp("test-memory-project-bad-id")
    _auth_as(test_user)
    try:
        result = await _call(
            mcp, "set_memory_project", {"memory_id": "not-a-uuid"}
        )
    finally:
        set_current_user(None)

    assert result == {"error": "Invalid memory ID format: not-a-uuid"}


# ---------------------------------------------------------------------------
# Non-destructive archived ("done") state
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def files_web_client(db_pool, test_user):
    """A session-cookie web client for the current test user, with CSRF."""
    session_token = await create_session(db_pool, test_user["id"])
    csrf_token = "test-csrf-files-token"
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={
            SESSION_COOKIE_NAME: session_token,
            CSRF_COOKIE_NAME: csrf_token,
        },
    ) as client:
        client._csrf_token = csrf_token  # type: ignore[attr-defined]
        yield client


@pytest.mark.asyncio
async def test_archiving_leaves_revisions_and_content_byte_identical(
    db_pool, test_user, clean_test_data, tmp_path
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    created = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="archive-me.md",
        content=b"# First version\n",
    )
    await service.update(
        file_id=str(created["id"]),
        org_id=org_id,
        user_id=user_id,
        edited_by=user_id,
        content=b"# Second version\n",
        change_summary="Revised",
    )
    file_id = str(created["id"])

    storage_keys = await service.repository.list_storage_keys_owned(
        file_id, org_id, user_id
    )
    assert len(storage_keys) == 2
    stored_before = {
        (provider, key): await service.registry.get(provider).get(key)
        for provider, key in storage_keys
    }

    async with db_pool.acquire() as conn:
        file_before = dict(
            await conn.fetchrow("SELECT * FROM user_files WHERE id = $1::uuid", file_id)
        )
        revisions_before = [
            dict(row)
            for row in await conn.fetch(
                """SELECT * FROM user_file_revisions
                   WHERE file_id = $1::uuid ORDER BY revision_number""",
                file_id,
            )
        ]
    assert file_before["archived_at"] is None

    result = await service.archive([file_id], org_id=org_id, user_id=user_id)
    assert result["action"] == "archive"
    assert result["summary"] == {"updated": 1, "unchanged": 0, "not_found": 0}

    async with db_pool.acquire() as conn:
        file_after = dict(
            await conn.fetchrow("SELECT * FROM user_files WHERE id = $1::uuid", file_id)
        )
        revisions_after = [
            dict(row)
            for row in await conn.fetch(
                """SELECT * FROM user_file_revisions
                   WHERE file_id = $1::uuid ORDER BY revision_number""",
                file_id,
            )
        ]

    assert file_after["archived_at"] is not None
    # Only the archiving marker changed: bytes, checksums, current revision,
    # provenance, and updated_at all stay exactly as they were.
    changed = {
        column
        for column in file_before
        if file_before[column] != file_after[column]
    }
    assert changed == {"archived_at"}
    assert revisions_after == revisions_before

    for key, content in stored_before.items():
        provider, storage_key = key
        assert await service.registry.get(provider).get(storage_key) == content

    item, content = await service.read_owned(file_id, org_id, user_id)
    assert content == b"# Second version\n"

    # A delete after archiving still removes every stored revision object.
    assert await service.delete_owned(file_id, org_id, user_id) is True
    for provider, storage_key in storage_keys:
        with pytest.raises(FileNotFoundError):
            await service.registry.get(provider).get(storage_key)


@pytest.mark.asyncio
async def test_archiving_never_touches_another_owners_file(
    db_pool, test_user, test_organization, clean_test_data, tmp_path
):
    org_id = str(test_organization["id"])
    owner_id = str(test_user["id"])
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}archive-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}archive-other@test.com",
        display_name="Other archive user",
    )
    other_id = str(other_user["id"])
    service = _service(db_pool, tmp_path)
    created = await service.create(
        org_id=org_id,
        user_id=owner_id,
        created_by=owner_id,
        filename="private.md",
        content=b"# Private\n",
    )
    file_id = str(created["id"])

    result = await service.archive(
        [file_id, "not-a-uuid", str(uuid4())],
        org_id=org_id,
        user_id=other_id,
    )
    assert [item["outcome"] for item in result["results"]] == [
        "not_found",
        "not_found",
        "not_found",
    ]
    assert result["summary"] == {"updated": 0, "unchanged": 0, "not_found": 3}

    async with db_pool.acquire() as conn:
        archived_at = await conn.fetchval(
            "SELECT archived_at FROM user_files WHERE id = $1::uuid", file_id
        )
    assert archived_at is None
    # The other user's listing does not reveal the file at all.
    assert (await service.list(org_id, other_id))["items"] == []

    unarchive = await service.unarchive([file_id], org_id=org_id, user_id=other_id)
    assert unarchive["summary"] == {"updated": 0, "unchanged": 0, "not_found": 1}
    async with db_pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT archived_at FROM user_files WHERE id = $1::uuid", file_id
        ) is None


@pytest.mark.asyncio
async def test_archive_is_idempotent_and_unarchive_clears_the_timestamp(
    db_pool, test_user, tmp_path
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    first = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="done.txt",
        content=b"done\n",
    )
    file_id = str(first["id"])

    assert (await service.archive([file_id], org_id=org_id, user_id=user_id))[
        "summary"
    ] == {"updated": 1, "unchanged": 0, "not_found": 0}
    async with db_pool.acquire() as conn:
        stamp = await conn.fetchval(
            "SELECT archived_at FROM user_files WHERE id = $1::uuid", file_id
        )
    assert stamp is not None

    second = await service.archive([file_id], org_id=org_id, user_id=user_id)
    assert second["summary"] == {"updated": 0, "unchanged": 1, "not_found": 0}
    async with db_pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT archived_at FROM user_files WHERE id = $1::uuid", file_id
        ) == stamp

    cleared = await service.unarchive([file_id], org_id=org_id, user_id=user_id)
    assert cleared["action"] == "unarchive"
    assert cleared["summary"] == {"updated": 1, "unchanged": 0, "not_found": 0}
    async with db_pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT archived_at FROM user_files WHERE id = $1::uuid", file_id
        ) is None

    again = await service.unarchive([file_id], org_id=org_id, user_id=user_id)
    assert again["summary"] == {"updated": 0, "unchanged": 1, "not_found": 0}


@pytest.mark.asyncio
async def test_list_hides_archived_by_default_and_includes_on_request(
    db_pool, test_user, tmp_path
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    active = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="active.txt",
        content=b"active\n",
    )
    done = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="done.txt",
        content=b"done\n",
    )
    await service.archive([str(done["id"])], org_id=org_id, user_id=user_id)

    default = await service.list(org_id, user_id)
    assert [str(item["id"]) for item in default["items"]] == [str(active["id"])]
    assert default["total_count"] == 1
    assert default["unseen_count"] == 1

    both = await service.list(org_id, user_id, include_archived=True)
    assert {str(item["id"]) for item in both["items"]} == {
        str(active["id"]),
        str(done["id"]),
    }
    assert both["total_count"] == 2
    archived_item = next(
        item for item in both["items"] if str(item["id"]) == str(done["id"])
    )
    assert archived_item["archived_at"] is not None

    # include_archived widens past archived rows, never past deleted ones.
    await service.delete_owned(str(active["id"]), org_id, user_id)
    after_delete = await service.list(org_id, user_id, include_archived=True)
    assert [str(item["id"]) for item in after_delete["items"]] == [str(done["id"])]


@pytest.mark.asyncio
async def test_archived_partial_index_exists_and_plan_is_observed(
    db_pool, test_user, tmp_path
):
    """Prove the partial index exists, then record the planner's real choice.

    A tiny test table usually makes the planner prefer a sequential scan, so
    this test does not claim an index win it cannot see: if the plan does not
    use the index, it is skipped with the full EXPLAIN output in the reason.
    """
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    for index in range(25):
        await service.create(
            org_id=org_id,
            user_id=user_id,
            created_by=user_id,
            filename=f"planning-{index}.txt",
            content=b"x",
        )

    async with db_pool.acquire() as conn:
        indexdef = await conn.fetchval(
            """SELECT indexdef FROM pg_indexes
               WHERE schemaname = 'public'
                 AND indexname = 'idx_user_files_owner_live_unarchived'"""
        )
        plan_row = await conn.fetchrow(
            f"""EXPLAIN (FORMAT JSON)
                SELECT f.*,
                       f.current_revision > COALESCE(v.last_viewed_revision, 0)
                           AS has_unseen_revision
                FROM user_files f
                LEFT JOIN user_file_views v
                    ON v.file_id = f.id
                   AND v.organization_id = f.organization_id
                   AND v.user_id = f.user_id
                WHERE f.organization_id = '{org_id}'::uuid
                  AND f.user_id = '{user_id}'::uuid
                  AND f.deleted_at IS NULL
                  AND f.archived_at IS NULL
                ORDER BY has_unseen_revision DESC, f.updated_at DESC
                LIMIT 25"""
        )
    assert indexdef is not None
    assert "archived_at IS NULL" in indexdef
    assert "deleted_at IS NULL" in indexdef
    plan_text = json.dumps(plan_row[0])
    if "idx_user_files_owner_live_unarchived" not in plan_text:
        pytest.skip(f"planner declined the partial index; observed plan: {plan_text}")
    assert "idx_user_files_owner_live_unarchived" in plan_text


@pytest.mark.asyncio
async def test_bulk_archive_endpoint_is_scoped_idempotent_and_csrf_guarded(
    db_pool, test_user, test_organization, clean_test_data, tmp_path, files_web_client
):
    org_id = str(test_organization["id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    first = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="bulk-a.txt",
        content=b"a\n",
    )
    second = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="bulk-b.txt",
        content=b"b\n",
    )
    ids = [str(first["id"]), str(second["id"])]
    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]

    missing_csrf = await files_web_client.post(
        "/files/bulk-archive", json={"ids": ids, "action": "archive"}
    )
    assert missing_csrf.status_code == 403

    bad_action = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": ids, "action": "delete"},
        headers=headers,
    )
    assert bad_action.status_code == 422

    too_many = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": [str(uuid4()) for _ in range(101)], "action": "archive"},
        headers=headers,
    )
    assert too_many.status_code == 400

    archive = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": ids, "action": "archive"},
        headers=headers,
    )
    assert archive.status_code == 200
    payload = archive.json()
    assert payload["action"] == "archive"
    assert payload["summary"] == {"updated": 2, "unchanged": 0, "not_found": 0}
    assert [item["id"] for item in payload["results"]] == ids

    repeat = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": ids, "action": "archive"},
        headers=headers,
    )
    assert repeat.json()["summary"] == {"updated": 0, "unchanged": 2, "not_found": 0}

    foreign = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": [str(uuid4())], "action": "unarchive"},
        headers=headers,
    )
    assert foreign.json()["summary"] == {
        "updated": 0,
        "unchanged": 0,
        "not_found": 1,
    }

    unarchive = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": ids, "action": "unarchive"},
        headers=headers,
    )
    assert unarchive.json()["summary"] == {
        "updated": 2,
        "unchanged": 0,
        "not_found": 0,
    }


# ---------------------------------------------------------------------------
# Bulk mark-seen endpoint (forward path and its undo)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_seen_endpoint_drops_the_count_and_returns_outcomes(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    first = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="bulk-seen-a.txt"
    )
    second = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="bulk-seen-b.txt"
    )
    third = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="bulk-seen-c.txt"
    )
    assert await repo.count_unseen_files(org_id, user_id) == 3
    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]

    response = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [first, second], "action": "seen"},
        headers=headers,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["action"] == "mark_seen"
    assert payload["summary"] == {"updated": 2, "unchanged": 0, "not_found": 0}
    assert [item["id"] for item in payload["results"]] == [first, second]
    # The refreshed count rides along, so the client needs no second request.
    assert payload["unseen_count"] == 1
    assert await repo.count_unseen_files(org_id, user_id) == 1

    # ``action`` defaults to the forward direction.
    defaulted = await files_web_client.post(
        "/files/bulk-seen", json={"ids": [third]}, headers=headers
    )
    assert defaulted.status_code == 200
    assert defaulted.json()["summary"] == {
        "updated": 1,
        "unchanged": 0,
        "not_found": 0,
    }
    assert defaulted.json()["unseen_count"] == 0


@pytest.mark.asyncio
async def test_files_page_badge_reflects_the_file_level_seen_state(
    db_pool, test_user, tmp_path, files_web_client
):
    """The rendered page header and nav badge track seen_at, not revisions."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    first = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="badge-a.txt"
    )
    await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="badge-b.txt"
    )
    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]

    def _nav_badge(html: str) -> str:
        match = re.search(r'data-live-badge="files"[^>]*>\s*(\d+)', html)
        assert match, "files nav badge not rendered"
        return match.group(1)

    initial = (await files_web_client.get("/files")).text
    assert "2 new" in initial  # both files are unseen on first render
    assert _nav_badge(initial) == "2"

    await files_web_client.post(
        "/files/bulk-seen", json={"ids": [first]}, headers=headers
    )
    marked = (await files_web_client.get("/files")).text
    assert "1 new" in marked
    assert _nav_badge(marked) == "1"

    await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [first], "action": "unseen"},
        headers=headers,
    )
    undone = (await files_web_client.get("/files")).text
    assert "2 new" in undone
    assert _nav_badge(undone) == "2"


@pytest.mark.asyncio
async def test_files_page_offers_mark_seen_primary_and_unseen_undo(
    db_pool, test_user, tmp_path, files_web_client
):
    """The active view's bar leads with the reversible seen action."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="unseen-row.txt",
        content=b"unseen\n",
    )
    seen = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="seen-row.txt",
        content=b"seen\n",
    )
    await service.mark_seen([str(seen["id"])], org_id=org_id, user_id=user_id)

    html = (await files_web_client.get("/files")).text

    # Seen is the primary action; archive stays and keeps its confirm copy.
    assert 'data-file-action="seen"' in html
    assert "Mark as seen" in html
    assert 'data-file-action="archive"' in html
    assert "Archived files leave this list but are kept in full" in html
    # The inverse action is present for the all-seen case, hidden initially.
    assert 'data-file-action="unseen"' in html
    assert "Mark unseen" in html
    # Select-unseen sits beside select-all.
    assert "data-file-select-unseen" in html
    assert "Select unseen" in html
    # The badge is client-updatable and renders the unseen total.
    assert "data-file-unseen-badge" in html
    assert 'data-file-unseen-count="1"' in html

    # One unseen row and one seen row, with the marker only on the former.
    assert html.count('data-file-unseen="true"') == 1
    assert html.count('data-file-unseen="false"') == 1
    marker_classes = re.findall(r"data-file-unread[^>]*class=\"([^\"]*)\"", html)
    assert len(marker_classes) == 2
    assert sum("hidden" in classes for classes in marker_classes) == 1


@pytest.mark.asyncio
async def test_archived_view_keeps_only_unarchive_and_hides_unread_marker(
    db_pool, test_user, tmp_path, files_web_client
):
    """Archived rows are unchanged: no seen action, no unread dot."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    created = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="archived-marker.txt",
        content=b"archived\n",
    )
    await service.archive([str(created["id"])], org_id=org_id, user_id=user_id)

    html = (await files_web_client.get("/files?show_archived=1")).text
    assert 'data-file-action="unarchive"' in html
    # Match the rendered buttons, not the delegated script's selectors.
    assert '<button type="button" data-file-action="seen"' not in html
    assert '<button type="button" data-file-action="unseen"' not in html
    assert '<button type="button" data-file-select-unseen' not in html
    assert " data-file-unseen-badge data-file-unseen-count=" not in html
    assert html.count('data-file-unseen="false"') == 1
    marker_classes = re.findall(r"data-file-unread[^>]*class=\"([^\"]*)\"", html)
    assert marker_classes and all("hidden" in classes for classes in marker_classes)


@pytest.mark.asyncio
async def test_bulk_seen_rejects_bad_input_and_foreign_ids_without_writing(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    file_id = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="bulk-seen-guarded.txt"
    )
    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]

    # An unknown action is rejected with 400 before any write happens.
    rejected = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [file_id], "action": "delete"},
        headers=headers,
    )
    assert rejected.status_code == 400
    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", file_id
            )
            is None
        )
    assert await repo.count_unseen_files(org_id, user_id) == 1

    empty = await files_web_client.post(
        "/files/bulk-seen", json={"ids": [], "action": "seen"}, headers=headers
    )
    assert empty.status_code == 400

    # A foreign id and a malformed id are both not_found and change nothing.
    foreign = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [str(uuid4()), "not-a-uuid"], "action": "seen"},
        headers=headers,
    )
    assert foreign.status_code == 200
    assert foreign.json()["summary"] == {
        "updated": 0,
        "unchanged": 0,
        "not_found": 2,
    }
    assert foreign.json()["unseen_count"] == 1

    # Exact duplicates collapse to a single outcome, preserving first order.
    deduped = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [file_id, file_id], "action": "seen"},
        headers=headers,
    )
    assert deduped.status_code == 200
    assert [item["id"] for item in deduped.json()["results"]] == [file_id]
    assert deduped.json()["summary"] == {
        "updated": 1,
        "unchanged": 0,
        "not_found": 0,
    }
    assert deduped.json()["unseen_count"] == 0

    # Over the cap is rejected before any write; a fresh file stays unseen.
    await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="bulk-seen-fresh.txt"
    )
    too_many = await files_web_client.post(
        "/files/bulk-seen",
        json={
            "ids": [str(uuid4()) for _ in range(MAX_BULK_ARCHIVE_FILES + 1)],
            "action": "seen",
        },
        headers=headers,
    )
    assert too_many.status_code == 400
    assert await repo.count_unseen_files(org_id, user_id) == 1


@pytest.mark.asyncio
async def test_bulk_seen_undo_restores_the_count(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    first = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="undo-a.txt"
    )
    second = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="undo-b.txt"
    )
    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]

    marked = await files_web_client.post(
        "/files/bulk-seen", json={"ids": [first, second]}, headers=headers
    )
    assert marked.json()["unseen_count"] == 0

    undone = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [first, second], "action": "unseen"},
        headers=headers,
    )
    assert undone.status_code == 200
    assert undone.json()["action"] == "mark_unseen"
    assert undone.json()["summary"] == {
        "updated": 2,
        "unchanged": 0,
        "not_found": 0,
    }
    assert undone.json()["unseen_count"] == 2
    assert await repo.count_unseen_files(org_id, user_id) == 2

    # Repeating the undo is idempotent and still reports the real count.
    again = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [first], "action": "unseen"},
        headers=headers,
    )
    assert again.json()["summary"] == {
        "updated": 0,
        "unchanged": 1,
        "not_found": 0,
    }
    assert again.json()["unseen_count"] == 2


@pytest.mark.asyncio
async def test_marking_seen_leaves_the_active_list_and_archive_state_intact(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    ids = [
        await _create_owned_file(
            service, org_id=org_id, user_id=user_id, filename=f"keep-{index}.txt"
        )
        for index in range(3)
    ]
    before = await service.list(org_id, user_id)
    before_ids = [str(item["id"]) for item in before["items"]]
    assert sorted(before_ids) == sorted(ids)

    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]
    response = await files_web_client.post(
        "/files/bulk-seen", json={"ids": ids, "action": "seen"}, headers=headers
    )
    assert response.status_code == 200

    after = await service.list(org_id, user_id)
    after_ids = [str(item["id"]) for item in after["items"]]
    # Every row is still present and in exactly the same order.
    assert after_ids == before_ids

    async with db_pool.acquire() as conn:
        archived = await conn.fetch(
            """SELECT archived_at FROM user_files
               WHERE organization_id = $1::uuid AND user_id = $2::uuid""",
            org_id,
            user_id,
        )
    # Marking seen never touches the archive marker.
    assert all(row["archived_at"] is None for row in archived)


@pytest.mark.asyncio
async def test_archiving_an_unseen_file_removes_it_from_the_list_and_count(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    keep = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="archive-keep.txt"
    )
    gone = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="archive-gone.txt"
    )
    assert await repo.count_unseen_files(org_id, user_id) == 2

    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]
    archived = await files_web_client.post(
        "/files/bulk-archive",
        json={"ids": [gone], "action": "archive"},
        headers=headers,
    )
    assert archived.status_code == 200

    listed = await service.list(org_id, user_id)
    listed_ids = {str(item["id"]) for item in listed["items"]}
    assert listed_ids == {keep}
    assert await repo.count_unseen_files(org_id, user_id) == 1

    # Archiving is not "seeing": the row keeps its unseen marker but drops out
    # of both the active list and the badge count.
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT seen_at, archived_at FROM user_files WHERE id = $1::uuid",
            gone,
        )
    assert row["seen_at"] is None
    assert row["archived_at"] is not None


@pytest.mark.asyncio
async def test_bulk_seen_requires_a_session_and_a_csrf_token(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    file_id = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="csrf-guarded.txt"
    )

    # A bad CSRF token is rejected before anything else runs.
    bad_csrf = await files_web_client.post(
        "/files/bulk-seen",
        json={"ids": [file_id], "action": "seen"},
        headers={"X-CSRF-Token": "definitely-not-the-cookie"},
    )
    assert bad_csrf.status_code == 403

    # No cookies at all also fails CSRF, so the write is unreachable.
    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        no_cookie = await anon.post(
            "/files/bulk-seen", json={"ids": [file_id], "action": "seen"}
        )
    assert no_cookie.status_code == 403

    # A matching CSRF token with no session cookie gets past CSRF and is then
    # redirected to login: authentication, not CSRF, is the gate.
    csrf_only = "sessionless-csrf-token"
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={CSRF_COOKIE_NAME: csrf_only},
    ) as unauthenticated:
        redirect = await unauthenticated.post(
            "/files/bulk-seen",
            json={"ids": [file_id], "action": "seen"},
            headers={"X-CSRF-Token": csrf_only},
        )
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/login"

    # None of those attempts wrote the seen marker.
    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", file_id
            )
            is None
        )


# ---------------------------------------------------------------------------
# Files page selection / archive UI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_files_page_renders_selection_controls_and_archive_toggle(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    await _service(db_pool, tmp_path).create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="select-me.txt",
        content=b"selectable\n",
    )

    response = await files_web_client.get("/files")
    assert response.status_code == 200
    html = response.text

    # Per-row checkbox, header select-all, and the bulk bar with its action.
    assert "data-file-select" in html
    assert "data-file-select-all" in html
    assert 'data-file-bulk-bar' in html
    assert 'data-file-action="archive"' in html
    assert "data-file-selection-count" in html

    # The archived view is reachable, and the copy says archiving is reversible.
    assert "Show archived" in html
    assert "Nothing is deleted" in html
    assert "unarchive" in html.lower()

    # Same double-submit CSRF wiring as the handoffs page.
    assert 'meta name="csrf-token"' in html


@pytest.mark.asyncio
async def test_files_page_renders_archived_badge_and_unarchive_paths(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    created = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="already-archived.txt",
        content=b"kept\n",
    )
    file_id = str(created["id"])
    await service.archive([file_id], org_id=org_id, user_id=user_id)

    default = await files_web_client.get("/files")
    assert default.status_code == 200
    # The default view hides it; the toggle still advertises where it went.
    assert "already-archived.txt" not in default.text
    assert "Show archived" in default.text

    archived = await files_web_client.get("/files?show_archived=1")
    assert archived.status_code == 200
    html = archived.text
    assert "already-archived.txt" in html
    assert ">Archived</span>" in html
    assert 'data-file-archived="true"' in html
    # Per-row unarchive carries the row id; the bulk unarchive sits in the bar.
    assert f'data-file-action="unarchive" data-file-id="{file_id}"' in html
    assert html.count('data-file-action="unarchive"') >= 2
    assert "Show active files" in html


@pytest.mark.asyncio
async def test_files_page_renders_empty_and_non_empty_selection_states(
    db_pool, test_user, tmp_path, files_web_client
):
    empty = await files_web_client.get("/files")
    assert empty.status_code == 200
    html = empty.text
    # Empty list: no rows to select, so no select-all control and no rows.
    assert "No files yet" in html
    assert "data-file-empty" in html
    assert '<input type="checkbox" data-file-select-all' not in html
    assert 'data-file-archived="' not in html
    # The bar still renders its zero-selection label for the script to update.
    assert "0 files selected" in html

    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    await _service(db_pool, tmp_path).create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename="non-empty.txt",
        content=b"row\n",
    )

    non_empty = await files_web_client.get("/files")
    assert non_empty.status_code == 200
    html = non_empty.text
    assert '<input type="checkbox" data-file-select-all' in html
    assert html.count('data-file-archived="false"') == 1
    assert "0 files selected" in html


# ---------------------------------------------------------------------------
# Per-owner "seen" marker (migration 173)
# ---------------------------------------------------------------------------


async def _create_owned_file(
    service, *, org_id: str, user_id: str, filename: str, content: bytes = b"x\n"
) -> str:
    created = await service.create(
        org_id=org_id,
        user_id=user_id,
        created_by=user_id,
        filename=filename,
        content=content,
    )
    return str(created["id"])


@pytest.mark.asyncio
async def test_marking_seen_sets_only_the_seen_column(db_pool, test_user, tmp_path):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    file_id = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="seen-once.txt"
    )

    async with db_pool.acquire() as conn:
        before = dict(
            await conn.fetchrow(
                "SELECT * FROM user_files WHERE id = $1::uuid", file_id
            )
        )
    assert before["seen_at"] is None

    result = await repo.mark_seen_bulk(org_id, user_id, [file_id])
    assert result["action"] == "mark_seen"
    assert result["results"] == [{"id": file_id, "outcome": "updated"}]
    assert result["summary"] == {"updated": 1, "unchanged": 0, "not_found": 0}

    async with db_pool.acquire() as conn:
        after = dict(
            await conn.fetchrow(
                "SELECT * FROM user_files WHERE id = $1::uuid", file_id
            )
        )
    changed = {column for column in before if before[column] != after[column]}
    # Exactly the seen marker moved: archived_at, updated_at, provenance,
    # revisions and stored bytes are all untouched.
    assert changed == {"seen_at"}
    assert after["seen_at"] is not None
    assert after["archived_at"] is None


@pytest.mark.asyncio
async def test_mark_seen_is_idempotent_and_undo_clears_the_timestamp(
    db_pool, test_user, tmp_path
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    file_id = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="seen-twice.txt"
    )

    first = await repo.mark_seen_bulk(org_id, user_id, [file_id])
    assert first["summary"] == {"updated": 1, "unchanged": 0, "not_found": 0}
    async with db_pool.acquire() as conn:
        stamp = await conn.fetchval(
            "SELECT seen_at::text FROM user_files WHERE id = $1::uuid", file_id
        )
    assert stamp is not None

    # Exact duplicates collapse, mirroring set_archived_bulk.
    repeat = await repo.mark_seen_bulk(org_id, user_id, [file_id, file_id])
    assert repeat["results"] == [{"id": file_id, "outcome": "unchanged"}]
    assert repeat["summary"] == {"updated": 0, "unchanged": 1, "not_found": 0}
    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at::text FROM user_files WHERE id = $1::uuid", file_id
            )
            == stamp
        )

    cleared = await repo.mark_unseen_bulk(org_id, user_id, [file_id])
    assert cleared["action"] == "mark_unseen"
    assert cleared["summary"] == {"updated": 1, "unchanged": 0, "not_found": 0}
    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", file_id
            )
            is None
        )

    again = await repo.mark_unseen_bulk(org_id, user_id, [file_id])
    assert again["summary"] == {"updated": 0, "unchanged": 1, "not_found": 0}


@pytest.mark.asyncio
async def test_mark_seen_fails_closed_for_foreign_users_orgs_and_missing_ids(
    db_pool, test_user, test_organization, clean_test_data, tmp_path
):
    org_id = str(test_organization["id"])
    owner_id = str(test_user["id"])
    repo = UserFileRepository(db_pool)
    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}seen-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}seen-other@test.com",
        display_name="Other seen user",
    )
    other_id = str(other_user["id"])
    foreign_org = await OrganizationRepository(db_pool).create(
        name=f"{clean_test_data}seen-foreign-org"
    )
    foreign_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}seen-foreign-user",
        provider="local",
        organization_id=foreign_org["id"],
        email=f"{clean_test_data}seen-foreign@test.com",
        display_name="Foreign seen user",
    )
    foreign_id = str(foreign_user["id"])
    service = _service(db_pool, tmp_path)
    owner_file = await _create_owned_file(
        service, org_id=org_id, user_id=owner_id, filename="owner-seen.txt"
    )
    foreign_file = await _create_owned_file(
        service,
        org_id=str(foreign_org["id"]),
        user_id=foreign_id,
        filename="foreign-seen.txt",
    )
    missing = str(uuid4())

    result = await repo.mark_seen_bulk(
        org_id, other_id, [owner_file, foreign_file, missing, "not-a-uuid"]
    )
    assert [item["outcome"] for item in result["results"]] == ["not_found"] * 4
    assert result["summary"] == {"updated": 0, "unchanged": 0, "not_found": 4}
    # A foreign id and a nonexistent id are indistinguishable.
    assert result["results"][1]["outcome"] == result["results"][2]["outcome"]

    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", owner_file
            )
            is None
        )
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", foreign_file
            )
            is None
        )

    # Acting as the owner, another organization's file is still not_found.
    own_attempt = await repo.mark_seen_bulk(
        org_id, owner_id, [foreign_file, missing]
    )
    assert own_attempt["summary"] == {
        "updated": 0,
        "unchanged": 0,
        "not_found": 2,
    }
    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", foreign_file
            )
            is None
        )

    with pytest.raises(ValueError):
        await repo.mark_seen_bulk(
            org_id,
            owner_id,
            [str(uuid4()) for _ in range(MAX_BULK_ARCHIVE_FILES + 1)],
        )


@pytest.mark.asyncio
async def test_unseen_count_excludes_archived_and_undo_restores_it(
    db_pool, test_user, tmp_path
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    first = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="unseen-a.txt"
    )
    second = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="unseen-b.txt"
    )
    third = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="unseen-c.txt"
    )

    assert await repo.count_unseen_files(org_id, user_id) == 3
    marked = await repo.mark_seen_bulk(org_id, user_id, [first, second])
    assert marked["summary"]["updated"] == 2
    assert await repo.count_unseen_files(org_id, user_id) == 1

    # An archived file is still unseen, but the badge does not count it, and
    # archiving itself never touches the seen marker.
    await service.archive([third], org_id=org_id, user_id=user_id)
    async with db_pool.acquire() as conn:
        archived_row = dict(
            await conn.fetchrow(
                "SELECT seen_at, archived_at FROM user_files WHERE id = $1::uuid",
                third,
            )
        )
    assert archived_row["seen_at"] is None
    assert archived_row["archived_at"] is not None
    assert await repo.count_unseen_files(org_id, user_id) == 0

    # Marking an archived file seen writes seen_at and leaves archived_at set:
    # the two markers are orthogonal.
    seen_archived = await repo.mark_seen_bulk(org_id, user_id, [third])
    assert seen_archived["summary"] == {
        "updated": 1,
        "unchanged": 0,
        "not_found": 0,
    }
    async with db_pool.acquire() as conn:
        row = dict(
            await conn.fetchrow(
                "SELECT seen_at, archived_at FROM user_files WHERE id = $1::uuid",
                third,
            )
        )
    assert row["seen_at"] is not None
    assert row["archived_at"] is not None
    assert await repo.count_unseen_files(org_id, user_id) == 0

    # Undo restores the count for a live file...
    undone = await repo.mark_unseen_bulk(org_id, user_id, [first])
    assert undone["summary"] == {"updated": 1, "unchanged": 0, "not_found": 0}
    assert await repo.count_unseen_files(org_id, user_id) == 1

    # ...but undoing an archived file stays out of the badge.
    await repo.mark_unseen_bulk(org_id, user_id, [third])
    assert await repo.count_unseen_files(org_id, user_id) == 1

    # Deleted rows never count either.
    fourth = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="unseen-deleted.txt"
    )
    assert await repo.count_unseen_files(org_id, user_id) == 2
    assert await service.delete_owned(fourth, org_id, user_id) is True
    assert await repo.count_unseen_files(org_id, user_id) == 1


@pytest.mark.asyncio
async def test_seen_migration_is_reversible_inside_a_rolled_back_transaction(db_pool):
    """Apply down, then up, inside a transaction that is rolled back.

    The runner has already applied 173 to the session database; this test
    proves both halves of the migration are valid and reversible without
    leaving any change of its own behind.
    """
    migrations = Path("src/lucent/db/migrations")
    up_sql = (migrations / "173_user_files_seen_at.sql").read_text()
    down_sql = (migrations / "173_user_files_seen_at.down.sql").read_text()

    async with db_pool.acquire() as conn:
        baseline_column = await conn.fetchval(
            """SELECT COUNT(*) FROM information_schema.columns
               WHERE table_name = 'user_files' AND column_name = 'seen_at'"""
        )
        baseline_index = await conn.fetchval(
            "SELECT to_regclass('public.idx_user_files_owner_unseen') IS NOT NULL"
        )
        assert baseline_column == 1
        assert baseline_index is True

        class _RollBackError(Exception):
            pass

        try:
            async with conn.transaction():
                await conn.execute(down_sql)
                assert (
                    await conn.fetchval(
                        """SELECT to_regclass('public.idx_user_files_owner_unseen')"""
                    )
                    is None
                )
                assert (
                    await conn.fetchval(
                        """SELECT COUNT(*) FROM information_schema.columns
                           WHERE table_name = 'user_files'
                             AND column_name = 'seen_at'"""
                    )
                    == 0
                )
                # The down migration never touches archived_at.
                assert (
                    await conn.fetchval(
                        """SELECT COUNT(*) FROM information_schema.columns
                           WHERE table_name = 'user_files'
                             AND column_name = 'archived_at'"""
                    )
                    == 1
                )

                await conn.execute(up_sql)
                indexdef = await conn.fetchval(
                    """SELECT indexdef FROM pg_indexes
                       WHERE schemaname = 'public'
                         AND indexname = 'idx_user_files_owner_unseen'"""
                )
                assert indexdef is not None
                assert "seen_at IS NULL" in indexdef
                assert "archived_at IS NULL" in indexdef
                assert (
                    await conn.fetchval(
                        """SELECT COUNT(*) FROM information_schema.columns
                           WHERE table_name = 'user_files'
                             AND column_name = 'seen_at'"""
                    )
                    == 1
                )
                raise _RollBackError
        except _RollBackError:
            pass

        # Rolled back: the schema is exactly the pre-test baseline, so the
        # test neither applied nor unapplied anything durably.
        assert (
            await conn.fetchval(
                """SELECT COUNT(*) FROM information_schema.columns
                   WHERE table_name = 'user_files' AND column_name = 'seen_at'"""
            )
            == 1
        )
        assert (
            await conn.fetchval(
                "SELECT to_regclass('public.idx_user_files_owner_unseen') IS NOT NULL"
            )
            is True
        )


@pytest.mark.asyncio
async def test_unseen_count_query_uses_the_partial_index(
    db_pool, test_user, clean_test_data, tmp_path
):
    """EXPLAIN the real unseen-count query and require the index in the plan.

    A tiny table makes the planner prefer a sequential scan, so a noise owner
    supplies realistic row volume; the index must then appear in the actual
    plan, not merely exist in the catalog.
    """
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    for index in range(3):
        await _create_owned_file(
            service,
            org_id=org_id,
            user_id=user_id,
            filename=f"indexed-unseen-{index}.txt",
        )

    noise = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}seen-noise-user",
        provider="local",
        organization_id=test_user["organization_id"],
        email=f"{clean_test_data}seen-noise@test.com",
        display_name="Seen noise user",
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO user_files (
                   organization_id, user_id, created_by, filename, display_name,
                   provider, storage_key, size_bytes, checksum_sha256
               )
               SELECT $1::uuid, $2::uuid, $2::uuid,
                      'noise-' || g || '.txt', 'noise-' || g || '.txt',
                      'local', 'noise/' || ($2::uuid)::text || '/' || g, 1,
                      repeat('a', 64)
               FROM generate_series(1, 1000) AS g""",
            org_id,
            str(noise["id"]),
        )
        await conn.execute("ANALYZE user_files")
        plan_row = await conn.fetchrow(
            f"""EXPLAIN (FORMAT JSON)
                SELECT COUNT(*)
                FROM user_files
                WHERE organization_id = '{org_id}'::uuid
                  AND user_id = '{user_id}'::uuid
                  AND seen_at IS NULL
                  AND archived_at IS NULL
                  AND deleted_at IS NULL"""
        )

    plan = plan_row[0]
    if isinstance(plan, str):
        plan = json.loads(plan)
    plan_text = json.dumps(plan)
    assert "idx_user_files_owner_unseen" in plan_text, plan_text
    assert "Index Scan" in plan_text, plan_text


# ---------------------------------------------------------------------------
# Files list pagination
# ---------------------------------------------------------------------------


async def _seed_files(service, org_id, user_id, count, prefix):
    """Create ``count`` files oldest-first and return their ids in that order."""
    ids = []
    for index in range(count):
        item = await service.create(
            org_id=org_id,
            user_id=user_id,
            created_by=user_id,
            filename=f"{prefix}-{index}.txt",
            content=f"{prefix} {index}\n".encode(),
        )
        ids.append(str(item["id"]))
    return ids


@pytest.mark.asyncio
async def test_list_pages_partition_the_full_set_with_a_total_order(
    db_pool, test_user, tmp_path
):
    """Page 1 + page 2 cover every row exactly once, in a knowable order.

    This is the regression that proves the original bug is fixed: a list sorted
    only by ``updated_at`` has no total order, so OFFSET pagination can repeat
    or skip rows when timestamps tie. The PK tiebreaker makes the order total.
    """
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    total = FILES_PAGE_SIZE + 5
    seeded = await _seed_files(service, org_id, user_id, total, "page")

    # Distinct, strictly decreasing updated_at values make the pre-change
    # "newest first" order knowable: seeded[0] is newest, seeded[-1] oldest.
    async with db_pool.acquire() as conn:
        for index, file_id in enumerate(seeded):
            await conn.execute(
                """UPDATE user_files
                   SET updated_at = NOW() - make_interval(secs => $2)
                   WHERE id = $1::uuid""",
                file_id,
                index,
            )

    first = await service.list(
        org_id, user_id, limit=FILES_PAGE_SIZE, offset=0
    )
    second = await service.list(
        org_id, user_id, limit=FILES_PAGE_SIZE, offset=FILES_PAGE_SIZE
    )
    first_ids = [str(item["id"]) for item in first["items"]]
    second_ids = [str(item["id"]) for item in second["items"]]

    # Page 1 is the same first N rows, in the same order, the unpaginated list
    # produced (existing sort fields untouched; only a tiebreaker was appended).
    assert first_ids == seeded[:FILES_PAGE_SIZE]
    assert second_ids == seeded[FILES_PAGE_SIZE:]
    # The two pages partition the seeded set exactly once: no duplicate, no gap.
    assert sorted(first_ids + second_ids) == sorted(seeded)
    assert len(set(first_ids + second_ids)) == total
    # The total is filter-wide, independent of which page was requested.
    assert first["total_count"] == second["total_count"] == total

    # Force every row to one timestamp so only the id tiebreaker orders the
    # tied set. Page boundaries must still partition it exactly.
    async with db_pool.acquire() as conn:
        await conn.execute(
            """UPDATE user_files SET updated_at = '2026-01-01T00:00:00Z'
               WHERE id = ANY($1::uuid[])""",
            [UUID(file_id) for file_id in seeded],
        )
    tied_first = await service.list(
        org_id, user_id, limit=FILES_PAGE_SIZE, offset=0
    )
    tied_second = await service.list(
        org_id, user_id, limit=FILES_PAGE_SIZE, offset=FILES_PAGE_SIZE
    )
    tied_ids = [
        str(item["id"]) for item in tied_first["items"] + tied_second["items"]
    ]
    assert len(tied_ids) == total
    assert sorted(tied_ids) == sorted(seeded)
    assert tied_first["total_count"] == tied_second["total_count"] == total


@pytest.mark.asyncio
async def test_list_clamps_absurd_limits_and_an_out_of_range_page(
    db_pool, test_user, tmp_path
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    seeded = await _seed_files(service, org_id, user_id, 3, "clamp")

    # Absurd page size is clamped to the ceiling rather than handed to SQL.
    huge = await service.list(org_id, user_id, limit=10**9, offset=0)
    assert huge["limit"] == 100
    assert {str(item["id"]) for item in huge["items"]} == set(seeded)

    # Non-positive page size still returns a usable page.
    tiny = await service.list(org_id, user_id, limit=0, offset=-10)
    assert tiny["limit"] == 1
    assert tiny["offset"] == 0
    assert len(tiny["items"]) == 1

    # A page past the end is an empty page with the real total, not an error.
    past_end = await service.list(org_id, user_id, limit=25, offset=1000)
    assert past_end["items"] == []
    assert past_end["total_count"] == len(seeded)

    # A pathological page number cannot push OFFSET outside bigint's range and
    # crash the query; it still returns an empty page with the correct total.
    overflow = await service.list(org_id, user_id, limit=25, offset=10**30)
    assert overflow["items"] == []
    assert overflow["total_count"] == len(seeded)


@pytest.mark.asyncio
async def test_files_page_clamps_page_and_returns_empty_past_the_end(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    await _seed_files(service, org_id, user_id, 12, "webpage")

    first = await files_web_client.get("/files?per_page=10")
    assert first.status_code == 200
    assert "Page 1 of 2" in first.text

    # page<1 becomes page 1.
    clamped = await files_web_client.get("/files?page=0&per_page=10")
    assert clamped.status_code == 200
    assert "Page 1 of 2" in clamped.text

    # A page past the end renders an out-of-range page with the correct total,
    # not a 500, not a redirect loop, and never the "no files yet" empty-account
    # copy that would read as data loss.
    past_end = await files_web_client.get("/files?page=99&per_page=10")
    assert past_end.status_code == 200
    assert "No files on this page" in past_end.text
    assert "No files yet" not in past_end.text
    assert "Go to page 1" in past_end.text
    assert 'data-file-page-first href="/files?page=1&per_page=10"' in past_end.text
    assert "Page 99 of 2" in past_end.text


@pytest.mark.asyncio
async def test_show_archived_paginates_separately_and_keeps_the_toggle(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    await _seed_files(service, org_id, user_id, 15, "active")
    archived = await _seed_files(service, org_id, user_id, 12, "archived")
    await service.archive(archived, org_id=org_id, user_id=user_id)

    # Active view: 15 rows over two pages of 10.
    active_page1 = await files_web_client.get("/files?per_page=10")
    active_page2 = await files_web_client.get("/files?per_page=10&page=2")
    assert "Page 1 of 2" in active_page1.text
    assert "Page 2 of 2" in active_page2.text
    # Newest first: the newest active row is on page 1, the oldest on page 2.
    assert "active-14.txt" in active_page1.text
    assert "active-0.txt" in active_page2.text
    assert "archived-0.txt" not in active_page1.text
    assert "archived-0.txt" not in active_page2.text

    # Archived view paginates on its own set: 12 rows over two pages of 10.
    archived_page1 = await files_web_client.get(
        "/files?show_archived=1&per_page=10"
    )
    archived_page2 = await files_web_client.get(
        "/files?show_archived=1&per_page=10&page=2"
    )
    assert "Page 1 of 2" in archived_page1.text
    assert "Page 2 of 2" in archived_page2.text
    assert "archived-11.txt" in archived_page1.text
    assert "archived-0.txt" in archived_page2.text
    assert "active-0.txt" not in archived_page1.text

    # Paging preserves the view toggle and the page size in both directions.
    assert 'href="/files?page=1&per_page=10&show_archived=1"' in archived_page2.text
    assert 'href="/files?page=1&per_page=10"' in active_page2.text


@pytest.mark.asyncio
async def test_files_pager_disables_the_ends_and_keeps_global_counts(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    await _seed_files(service, org_id, user_id, 12, "pager")
    archived = await _seed_files(service, org_id, user_id, 12, "pager-arch")
    await service.archive(archived, org_id=org_id, user_id=user_id)

    def sidebar_badge_count(body: str) -> str:
        match = re.search(
            r'data-live-badge="files".*?>\s*(\d+)\s*<', body, re.DOTALL
        )
        assert match, "sidebar files badge missing"
        return match.group(1)

    # Page 1: Previous is rendered disabled (not hidden) so the control cannot
    # jump; Next is a real link carrying the view's query params.
    first = await files_web_client.get("/files?per_page=10")
    assert "Page 1 of 2" in first.text
    assert 'data-file-page-prev aria-disabled="true"' in first.text
    assert 'data-file-page-prev href=' not in first.text
    assert 'data-file-page-next href="/files?page=2&per_page=10"' in first.text
    # The totals are filter-wide, never the rendered page size.
    assert '<span data-file-page-total class="text-gray-500">12 files</span>' in first.text
    assert 'data-file-unseen-count="12"' in first.text

    # Page 2: Next is disabled, Previous links back to page 1.
    second = await files_web_client.get("/files?per_page=10&page=2")
    assert "Page 2 of 2" in second.text
    assert 'data-file-page-next aria-disabled="true"' in second.text
    assert 'data-file-page-next href=' not in second.text
    assert 'data-file-page-prev href="/files?page=1&per_page=10"' in second.text
    assert '<span data-file-page-total class="text-gray-500">12 files</span>' in second.text

    # The header "new" pill and the sidebar badge are account-wide counts:
    # paging must not turn either into a per-page number.
    assert 'data-file-unseen-count="12"' in second.text
    assert sidebar_badge_count(first.text) == "12"
    assert sidebar_badge_count(second.text) == "12"

    # The archived view pages through its own set, and every pager link keeps
    # show_archived so paging never silently falls back to the active list.
    archived_first = await files_web_client.get("/files?show_archived=1&per_page=10")
    assert (
        'data-file-page-next href="/files?page=2&per_page=10&show_archived=1"'
        in archived_first.text
    )
    archived_second = await files_web_client.get(
        "/files?show_archived=1&per_page=10&page=2"
    )
    assert (
        'data-file-page-prev href="/files?page=1&per_page=10&show_archived=1"'
        in archived_second.text
    )
    assert "Page 2 of 2" in archived_second.text

    # An out-of-range archived page also offers a page-1 link inside the view.
    archived_past = await files_web_client.get(
        "/files?show_archived=1&per_page=10&page=99"
    )
    assert "No files on this page" in archived_past.text
    assert (
        'data-file-page-first href="/files?page=1&per_page=10&show_archived=1"'
        in archived_past.text
    )


@pytest.mark.asyncio
async def test_unseen_count_is_account_wide_and_unchanged_by_paging(
    db_pool, test_user, tmp_path, files_web_client
):
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    await _seed_files(service, org_id, user_id, 12, "unseen")
    archived = await _seed_files(service, org_id, user_id, 3, "seen-arch")
    await service.archive(archived, org_id=org_id, user_id=user_id)

    page1 = await service.list(org_id, user_id, limit=10, offset=0)
    page2 = await service.list(org_id, user_id, limit=10, offset=10)
    # The badge is an account-wide number, not the page size: 12 active unseen
    # files, and the archived rows never count.
    assert page1["unseen_count"] == 12
    assert page2["unseen_count"] == 12
    assert page1["total_count"] == page2["total_count"] == 12

    rendered1 = await files_web_client.get("/files?per_page=10")
    rendered2 = await files_web_client.get("/files?per_page=10&page=2")
    assert 'data-file-unseen-count="12"' in rendered1.text
    assert 'data-file-unseen-count="12"' in rendered2.text


@pytest.mark.asyncio
async def test_files_api_paginates_with_backward_compatible_metadata(
    db_pool, test_user, tmp_path, monkeypatch
):
    monkeypatch.setenv("LUCENT_FILE_STORAGE_PATH", str(tmp_path))
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    seeded = await _seed_files(service, org_id, user_id, 12, "api-page")

    app = create_app()

    def current(user):
        return CurrentUser(
            id=user["id"],
            organization_id=user["organization_id"],
            role="member",
            email=user.get("email"),
            display_name=user.get("display_name"),
            auth_method="api_key",
        )

    app.dependency_overrides[get_current_user] = lambda: current(test_user)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        page1 = (await client.get("/api/files?limit=10&offset=0")).json()
        page2 = (await client.get("/api/files?limit=10&offset=10")).json()

    ids = [item["id"] for item in page1["items"] + page2["items"]]
    assert sorted(ids) == sorted(seeded)
    assert len(set(ids)) == 12
    # Existing fields are untouched...
    assert page1["total_count"] == page2["total_count"] == 12
    assert page1["limit"] == page2["limit"] == 10
    # ...and pagination metadata is added alongside them.
    assert page1["page"] == 1 and page2["page"] == 2
    assert page1["page_size"] == page2["page_size"] == 10
    assert page1["page_count"] == page2["page_count"] == 2


# ---------------------------------------------------------------------------
# Whole-set "mark all unseen as seen" (POST /files/bulk-seen-all)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_seen_all_marks_the_whole_backlog_across_pages(
    db_pool, test_user, tmp_path, files_web_client
):
    """One call clears the account's unseen set, including rows never on page 1."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)
    # More than one page: FILES_PAGE_SIZE is 25, so seed 30.
    seeded = await _seed_files(
        service, org_id, user_id, FILES_PAGE_SIZE + 5, "seen-all"
    )
    assert await repo.count_unseen_files(org_id, user_id) == len(seeded)

    # Establish which rows the first page actually rendered; at least one
    # seeded file is not among them, so this is a genuine whole-set action.
    page_one = await repo.list_owned(org_id, user_id, limit=FILES_PAGE_SIZE, offset=0)
    page_one_ids = {item["id"] for item in page_one["items"]}
    beyond_page_one = [file_id for file_id in seeded if file_id not in page_one_ids]
    assert beyond_page_one, "seed must exceed one page for this proof"

    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]
    response = await files_web_client.post("/files/bulk-seen-all", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["updated"] == len(seeded)
    # The refreshed global count rides along so the badge updates in place.
    assert payload["unseen_count"] == 0

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id::text AS id, seen_at FROM user_files
               WHERE organization_id = $1::uuid AND user_id = $2::uuid""",
            org_id,
            user_id,
        )
    assert {row["id"] for row in rows} == set(seeded)
    assert all(row["seen_at"] is not None for row in rows)
    # Rows that were never rendered on page 1 are just as seen as the rest.
    seen_ids = {row["id"] for row in rows if row["seen_at"] is not None}
    assert set(beyond_page_one).issubset(seen_ids)

    assert await repo.count_unseen_files(org_id, user_id) == 0
    page = await files_web_client.get("/files")
    assert 'data-file-unseen-count="0"' in page.text


@pytest.mark.asyncio
async def test_bulk_seen_all_leaves_archived_deleted_and_foreign_rows_untouched(
    db_pool, test_user, test_organization, clean_test_data, tmp_path, files_web_client
):
    """The predicate excludes archived/deleted rows and every other owner."""
    org_id = str(test_organization["id"])
    owner_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    repo = UserFileRepository(db_pool)

    live_one = await _create_owned_file(
        service, org_id=org_id, user_id=owner_id, filename="all-live-a.txt"
    )
    live_two = await _create_owned_file(
        service, org_id=org_id, user_id=owner_id, filename="all-live-b.txt"
    )
    archived = await _create_owned_file(
        service, org_id=org_id, user_id=owner_id, filename="all-archived.txt"
    )
    await service.archive([archived], org_id=org_id, user_id=owner_id)
    deleted = await _create_owned_file(
        service, org_id=org_id, user_id=owner_id, filename="all-deleted.txt"
    )
    assert await service.delete_owned(deleted, org_id, owner_id) is True

    other_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}seen-all-other-user",
        provider="local",
        organization_id=test_organization["id"],
        email=f"{clean_test_data}seen-all-other@test.com",
        display_name="Other seen-all user",
    )
    other_user_file = await _create_owned_file(
        service,
        org_id=org_id,
        user_id=str(other_user["id"]),
        filename="all-other-user.txt",
    )
    foreign_org = await OrganizationRepository(db_pool).create(
        name=f"{clean_test_data}seen-all-foreign-org"
    )
    foreign_user = await UserRepository(db_pool).create(
        external_id=f"{clean_test_data}seen-all-foreign-user",
        provider="local",
        organization_id=foreign_org["id"],
        email=f"{clean_test_data}seen-all-foreign@test.com",
        display_name="Foreign seen-all user",
    )
    foreign_file = await _create_owned_file(
        service,
        org_id=str(foreign_org["id"]),
        user_id=str(foreign_user["id"]),
        filename="all-foreign.txt",
    )

    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]
    response = await files_web_client.post("/files/bulk-seen-all", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    # Only the two live, unarchived rows the owner can see.
    assert payload["updated"] == 2
    assert payload["unseen_count"] == 0

    async with db_pool.acquire() as conn:
        async def state(file_id: str) -> dict:
            return dict(
                await conn.fetchrow(
                    """SELECT seen_at, archived_at, deleted_at
                       FROM user_files WHERE id = $1::uuid""",
                    file_id,
                )
            )

        for file_id in (live_one, live_two):
            assert (await state(file_id))["seen_at"] is not None
        archived_row = await state(archived)
        assert archived_row["seen_at"] is None
        assert archived_row["archived_at"] is not None
        deleted_row = await state(deleted)
        assert deleted_row["seen_at"] is None
        assert deleted_row["deleted_at"] is not None
        assert (await state(other_user_file))["seen_at"] is None
        assert (await state(foreign_file))["seen_at"] is None

    assert await repo.count_unseen_files(org_id, owner_id) == 0
    assert await repo.count_unseen_files(org_id, str(other_user["id"])) == 1
    assert await repo.count_unseen_files(
        str(foreign_org["id"]), str(foreign_user["id"])
    ) == 1


@pytest.mark.asyncio
async def test_bulk_seen_all_is_idempotent_and_keeps_existing_timestamps(
    db_pool, test_user, tmp_path, files_web_client
):
    """A second call affects zero rows and never rewrites an existing seen_at."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    seeded = await _seed_files(service, org_id, user_id, 3, "seen-all-idem")
    headers = {"X-CSRF-Token": files_web_client._csrf_token}  # type: ignore[attr-defined]

    first = await files_web_client.post("/files/bulk-seen-all", headers=headers)
    assert first.status_code == 200
    assert first.json() == {"updated": 3, "unseen_count": 0}

    async with db_pool.acquire() as conn:
        before = {
            row["id"]: row["seen_at"]
            for row in await conn.fetch(
                """SELECT id::text AS id, seen_at::text AS seen_at
                   FROM user_files WHERE organization_id = $1::uuid
                     AND user_id = $2::uuid""",
                org_id,
                user_id,
            )
        }
    assert set(before) == set(seeded)
    assert all(value is not None for value in before.values())

    second = await files_web_client.post("/files/bulk-seen-all", headers=headers)
    assert second.status_code == 200
    assert second.json() == {"updated": 0, "unseen_count": 0}

    async with db_pool.acquire() as conn:
        after = {
            row["id"]: row["seen_at"]
            for row in await conn.fetch(
                """SELECT id::text AS id, seen_at::text AS seen_at
                   FROM user_files WHERE organization_id = $1::uuid
                     AND user_id = $2::uuid""",
                org_id,
                user_id,
            )
        }
    # Byte-identical timestamps: the guarded predicate excluded the rows.
    assert after == before


@pytest.mark.asyncio
async def test_bulk_seen_all_requires_a_session_and_a_csrf_token(
    db_pool, test_user, tmp_path, files_web_client
):
    """No write is reachable without a valid session and matching CSRF token."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    file_id = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="all-csrf-guarded.txt"
    )

    bad_csrf = await files_web_client.post(
        "/files/bulk-seen-all", headers={"X-CSRF-Token": "definitely-not-the-cookie"}
    )
    assert bad_csrf.status_code == 403

    app = create_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        no_cookie = await anon.post("/files/bulk-seen-all")
    assert no_cookie.status_code == 403

    csrf_only = "sessionless-seen-all-csrf"
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={CSRF_COOKIE_NAME: csrf_only},
    ) as unauthenticated:
        redirect = await unauthenticated.post(
            "/files/bulk-seen-all", headers={"X-CSRF-Token": csrf_only}
        )
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/login"

    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT seen_at FROM user_files WHERE id = $1::uuid", file_id
            )
            is None
        )


@pytest.mark.asyncio
async def test_files_page_offers_whole_set_seen_only_while_unseen_exists(
    db_pool, test_user, tmp_path, files_web_client
):
    """The account-wide action is distinct from the selection bar and gated."""
    org_id = str(test_user["organization_id"])
    user_id = str(test_user["id"])
    service = _service(db_pool, tmp_path)
    created = await _create_owned_file(
        service, org_id=org_id, user_id=user_id, filename="seen-all-ui.txt"
    )

    with_unseen = (await files_web_client.get("/files")).text
    assert '<button type="button" data-file-seen-all' in with_unseen
    assert "Mark all unseen as seen" in with_unseen
    # Confirm copy states the true scope and the reverse action.
    assert "across all pages" in with_unseen
    assert "Mark unseen" in with_unseen
    # It is not part of the per-selection bar's actions.
    seen_all_button = re.search(
        r'<button type="button" data-file-seen-all[^>]*class="([^"]*)"', with_unseen
    )
    assert seen_all_button and "hidden" not in seen_all_button.group(1)

    await files_web_client.post(
        "/files/bulk-seen-all",
        headers={"X-CSRF-Token": files_web_client._csrf_token},  # type: ignore[attr-defined]
    )
    emptied = (await files_web_client.get("/files")).text
    hidden_button = re.search(
        r'<button type="button" data-file-seen-all[^>]*class="([^"]*)"', emptied
    )
    assert hidden_button and "hidden" in hidden_button.group(1)

    await service.archive([created], org_id=org_id, user_id=user_id)
    archived_view = (await files_web_client.get("/files?show_archived=1")).text
    assert '<button type="button" data-file-seen-all' not in archived_view

