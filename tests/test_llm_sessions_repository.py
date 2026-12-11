"""Tests for persisted LLM session repository behavior."""

import pytest
import pytest_asyncio

from lucent.db.llm_sessions import LLMSessionRepository
from lucent.db.memory import MemoryRepository
from lucent.db.memory import MemoryRepository
from lucent.db.requests import RequestRepository


@pytest_asyncio.fixture(autouse=True)
async def cleanup_llm_session_rows(db_pool, test_user):
    yield
    org_id = test_user["organization_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM llm_sessions WHERE organization_id = $1", org_id)
        await conn.execute("DELETE FROM requests WHERE organization_id = $1", org_id)
        await conn.execute(
            """DELETE FROM memory_audit_log
               WHERE memory_id IN (
                   SELECT id FROM memories
                   WHERE organization_id = $1
                     AND metadata->>'source' = 'llm_session'
               )""",
            org_id,
        )
        await conn.execute(
            """DELETE FROM memory_access_log
               WHERE memory_id IN (
                   SELECT id FROM memories
                   WHERE organization_id = $1
                     AND metadata->>'source' = 'llm_session'
               )""",
            org_id,
        )
        await conn.execute(
            """DELETE FROM memories
               WHERE organization_id = $1
                 AND metadata->>'source' = 'llm_session'""",
            org_id,
        )


@pytest.mark.asyncio
async def test_llm_session_messages_events_and_request_origin(db_pool, test_user):
    session_repo = LLMSessionRepository(db_pool)
    request_repo = RequestRepository(db_pool)

    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Investigate widget persistence",
        engine="langchain",
        model="test-model",
    )

    user_message = await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content="Please persist this chat.",
    )
    assistant_message = await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="Persisted.",
    )
    event = await session_repo.add_event(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        message_id=user_message["id"],
        event_type="tool_call",
        tool_name="create_request",
        tool_input={"title": "Persist chats"},
    )

    req = await request_repo.create_request(
        title="Persist chats",
        org_id=str(test_user["organization_id"]),
        created_by=str(test_user["id"]),
        source="user",
    )
    await session_repo.link_request(
        session["id"],
        req["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        message_id=user_message["id"],
        event_id=event["id"],
    )

    refreshed_req = await request_repo.get_request(
        str(req["id"]),
        str(test_user["organization_id"]),
    )
    assert str(refreshed_req["origin_session_id"]) == str(session["id"])
    assert str(refreshed_req["origin_message_id"]) == str(user_message["id"])
    assert str(refreshed_req["origin_event_id"]) == str(event["id"])

    detail = await session_repo.get_session_detail(
        session["id"],
        test_user["organization_id"],
        user_id=test_user["id"],
    )
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][1]["id"] == assistant_message["id"]
    assert detail["events"][0]["tool_name"] == "create_request"
    assert detail["requests"][0]["request_title"] == "Persist chats"

    # A privileged detail loader may omit the owning user, but must still
    # carry its privileged role into scoped RLS context.
    privileged_detail = await session_repo.get_session_detail(
        session["id"],
        test_user["organization_id"],
        user_id=None,
        requester_role="owner",
    )
    assert [m["role"] for m in privileged_detail["messages"]] == ["user", "assistant"]

    # clean_test_data predates request tracking, so clean request/session rows
    # explicitly to keep teardown focused on the assertions above.
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM llm_sessions WHERE organization_id = $1",
            test_user["organization_id"],
        )
        await conn.execute(
            "DELETE FROM requests WHERE organization_id = $1",
            test_user["organization_id"],
        )


@pytest.mark.asyncio
async def test_list_messages_newest_first_windows_from_the_end_of_the_session(
    db_pool, test_user
):
    """Model context must be built from the tail of a conversation.

    ``limit`` alone returns the oldest N rows, which caps a long chat at its
    opening messages and silently drops everything said since. The oldest-first
    default must stay intact for the callers that rely on it, while
    ``newest_first`` selects the newest N *and still returns them oldest-first*
    so the replay order the model sees is chronological.
    """
    session_repo = LLMSessionRepository(db_pool)
    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Long conversation",
    )
    for index in range(6):
        await session_repo.add_message(
            session["id"],
            org_id=test_user["organization_id"],
            user_id=test_user["id"],
            role="user" if index % 2 == 0 else "assistant",
            content=f"message-{index}",
        )

    oldest = await session_repo.list_messages(
        session["id"], test_user["organization_id"], limit=2
    )
    newest = await session_repo.list_messages(
        session["id"], test_user["organization_id"], limit=2, newest_first=True
    )

    assert [m["content"] for m in oldest] == ["message-0", "message-1"]
    # Newest two rows, chronological within the window.
    assert [m["content"] for m in newest] == ["message-4", "message-5"]


@pytest.mark.asyncio
async def test_llm_session_events_append_across_turns(db_pool, test_user):
    session_repo = LLMSessionRepository(db_pool)
    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Keep tool history",
    )

    for turn_id, tool_name in (
        ("00000000-0000-0000-0000-000000000001", "store_user_file"),
        ("00000000-0000-0000-0000-000000000002", "edit_user_file"),
    ):
        await session_repo.add_event(
            session["id"],
            org_id=test_user["organization_id"],
            user_id=test_user["id"],
            turn_id=turn_id,
            event_type="tool_call",
            tool_name=tool_name,
        )
        await session_repo.add_event(
            session["id"],
            org_id=test_user["organization_id"],
            user_id=test_user["id"],
            turn_id=turn_id,
            event_type="tool_result",
            tool_name=tool_name,
            tool_output="completed",
        )

    events = await session_repo.list_events(session["id"], test_user["organization_id"])

    assert [event["sequence"] for event in events] == [1, 2, 3, 4]
    assert [event["tool_name"] for event in events] == [
        "store_user_file",
        "store_user_file",
        "edit_user_file",
        "edit_user_file",
    ]
    assert [str(event["turn_id"]) for event in events] == [
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0000-000000000002",
    ]


@pytest.mark.asyncio
async def test_session_experience_capture_skips_trivial_chat(db_pool, test_user):
    session_repo = LLMSessionRepository(db_pool)

    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Joke request",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content="Can you crack a joke?",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="Why did the database cross the road? To join the other table.",
    )

    result = await session_repo.maybe_capture_experience(
        session["id"],
        test_user["organization_id"],
        user_id=test_user["id"],
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "insufficient_signal"
    async with db_pool.acquire() as conn:
        count = await conn.fetchval(
            """SELECT COUNT(*) FROM memories
               WHERE organization_id = $1
                 AND metadata->>'session_id' = $2""",
            test_user["organization_id"],
            str(session["id"]),
        )
    assert count == 0


@pytest.mark.asyncio
async def test_session_experience_capture_creates_and_links_request_memory(
    db_pool, test_user
):
    session_repo = LLMSessionRepository(db_pool)
    request_repo = RequestRepository(db_pool)

    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Implement output artifacts",
    )
    user_message = await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content="Please implement output artifacts for requests and tasks.",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="Implemented task_outputs, API endpoints, MCP tooling, and UI cards.",
    )
    event = await session_repo.add_event(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        message_id=user_message["id"],
        event_type="tool_call",
        tool_name="create_request",
        tool_input={"title": "Implement output artifacts"},
    )
    req = await request_repo.create_request(
        title="Implement output artifacts",
        org_id=str(test_user["organization_id"]),
        created_by=str(test_user["id"]),
        source="user",
    )
    await session_repo.link_request(
        session["id"],
        req["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        message_id=user_message["id"],
        event_id=event["id"],
    )

    result = await session_repo.maybe_capture_experience(
        session["id"],
        test_user["organization_id"],
        user_id=test_user["id"],
    )

    assert result["status"] == "created"
    memory_id = result["memory_id"]
    async with db_pool.acquire() as conn:
        memory = await MemoryRepository(db_pool).get(
            memory_id,
            organization_id=test_user["organization_id"],
            user_id=test_user["id"],
        )
        link_count = await conn.fetchval(
            """SELECT COUNT(*) FROM request_memories
               WHERE request_id = $1 AND memory_id = $2 AND relation = 'context'""",
            req["id"],
            memory_id,
        )
    assert memory is not None
    assert memory["type"] == "experience"
    assert "session-experience" in memory["tags"]
    assert memory["metadata"]["session_id"] == str(session["id"])
    assert str(req["id"]) in memory["metadata"]["request_ids"]
    assert link_count == 1


@pytest.mark.asyncio
async def test_session_experience_capture_never_uses_session_title_as_username(
    db_pool, test_user
):
    """Attribution regression: a chat opener must not become memories.username.

    ``add_message`` derives the session title from the first user message, so
    before the fix that prose was passed straight into ``memories.username``.
    The author is the owning user record; session/message content is never an
    identity source.
    """
    session_repo = LLMSessionRepository(db_pool)
    request_repo = RequestRepository(db_pool)

    prose_opener = (
        "Hey friend! So a while ago we had you trying to do some development "
        "on your own and I wanted to check in about how that went"
    )
    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
    )
    user_message = await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content=prose_opener,
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="It went well; here is the summary of the work.",
    )
    event = await session_repo.add_event(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        message_id=user_message["id"],
        event_type="tool_call",
        tool_name="create_request",
        tool_input={"title": "Development check-in"},
    )
    req = await request_repo.create_request(
        title="Development check-in",
        org_id=str(test_user["organization_id"]),
        created_by=str(test_user["id"]),
        source="user",
    )
    await session_repo.link_request(
        session["id"],
        req["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        message_id=user_message["id"],
        event_id=event["id"],
    )

    # The defect's precondition: the session title really is the chat opener.
    stored_session = await session_repo.get_session(
        session["id"],
        test_user["organization_id"],
        user_id=test_user["id"],
    )
    assert stored_session["title"]
    assert stored_session["title"] in prose_opener

    result = await session_repo.maybe_capture_experience(
        session["id"],
        test_user["organization_id"],
        user_id=test_user["id"],
    )
    assert result["status"] == "created"

    async with db_pool.acquire() as conn:
        stored_username = await conn.fetchval(
            "SELECT username FROM memories WHERE id = $1",
            result["memory_id"],
        )
        stored_title = await conn.fetchval(
            "SELECT title FROM llm_sessions WHERE id = $1",
            session["id"],
        )

    assert stored_username == test_user["display_name"]
    # No substring of the user-authored text reached attribution.
    assert stored_title in prose_opener
    assert stored_title not in stored_username
    for fragment in ("Hey friend", "development", "check in"):
        assert fragment not in stored_username


@pytest.mark.asyncio
async def test_session_experience_capture_updates_existing_memory(db_pool, test_user):
    session_repo = LLMSessionRepository(db_pool)

    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Multi-turn implementation session",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content="Let's design a session experience capture system with criteria.",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="We can score linked requests, mutating tools, and transcript size.",
    )
    await session_repo.add_event(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        event_type="tool_call",
        tool_name="update_memory",
        tool_input={"memory_id": "example"},
    )

    first = await session_repo.maybe_capture_experience(
        session["id"], test_user["organization_id"], user_id=test_user["id"]
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content="Add tests so the capture updates instead of duplicating.",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="Added update-path tests for the auto-captured experience memory.",
    )
    second = await session_repo.maybe_capture_experience(
        session["id"], test_user["organization_id"], user_id=test_user["id"]
    )

    assert first["status"] == "created"
    assert second["status"] == "updated"
    assert second["memory_id"] == first["memory_id"]
    memory = await MemoryRepository(db_pool).get(
        second["memory_id"],
        organization_id=test_user["organization_id"],
        user_id=test_user["id"],
    )
    assert memory is not None
    assert memory["type"] == "experience"
    assert memory["metadata"]["session_id"] == str(session["id"])


@pytest.mark.asyncio
async def test_session_experience_capture_uses_model_content_override(db_pool, test_user):
    session_repo = LLMSessionRepository(db_pool)

    session = await session_repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Model summarized session",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="user",
        content="Let's implement model-written session summaries.",
    )
    await session_repo.add_message(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        role="assistant",
        content="I added a configurable summary model call and fallback path.",
    )
    await session_repo.add_event(
        session["id"],
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        event_type="tool_call",
        tool_name="update_memory",
        tool_input={"memory_id": "example"},
    )

    summary = (
        "## Session Summary\n\n"
        "The session replaced metadata-like capture with a narrative summary.\n\n"
        "## What Happened\n\n"
        "- Added model-generated session summaries.\n\n"
        "## Why It Matters\n\n"
        "Future Lucent can recover the actual work context.\n\n"
        "## Follow-up\n\n"
        "- None identified."
    )
    result = await session_repo.maybe_capture_experience(
        session["id"],
        test_user["organization_id"],
        user_id=test_user["id"],
        content_override=summary,
        summary_mode="model",
        summary_model="summary-model",
    )

    assert result["status"] == "created"
    async with db_pool.acquire() as conn:
        memory = await MemoryRepository(db_pool).get(
            result["memory_id"],
            organization_id=test_user["organization_id"],
            user_id=test_user["id"],
        )
    assert memory["content"] == summary
    assert memory["metadata"]["summary_mode"] == "model"
    assert memory["metadata"]["summary_model"] == "summary-model"


@pytest.mark.asyncio
async def test_replay_messages_includes_tool_results_exactly_once(db_pool, test_user):
    """Model context must carry the tool results the turn actually used.

    ``llm_messages`` holds only user/assistant prose; tool I/O lives in
    ``llm_session_events``. Before replay existed, a resumed conversation handed
    the model its own narration ("let me check…") with no results in between —
    the exact shape that invites fabricated IDs and numbers.

    A user row and its reply share one ``turn_id``, so expanding a turn's events
    per row replayed every tool round twice. Each round must appear once, in
    order, and framed as already executed.
    """
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Tool replay",
    )
    turn_id = "11111111-1111-1111-1111-111111111111"
    await repo.add_message(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        role="user", content="what remotes exist?", turn_id=turn_id,
    )
    await repo.add_event(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        turn_id=turn_id, turn_seq=1, event_type="tool_call",
        tool_name="list_remotes", tool_input={"limit": 3},
    )
    await repo.add_event(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        turn_id=turn_id, turn_seq=2, event_type="tool_result",
        tool_name="list_remotes", tool_output='{"remotes": []}',
    )
    await repo.add_event(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        turn_id=turn_id, turn_seq=3, event_type="message",
        raw={"content": "No remotes are registered."},
    )
    await repo.add_message(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        role="assistant", content="No remotes are registered.", turn_id=turn_id,
    )

    replay = await repo.replay_messages(
        session["id"], test_user["organization_id"], user_id=test_user["id"]
    )
    contents = [m["content"] for m in replay]

    assert sum("Tool call (already executed" in c for c in contents) == 1
    assert sum("Tool result (list_remotes)" in c for c in contents) == 1
    # The reply is replayed from its durable message exactly once.
    assert contents.count("No remotes are registered.") == 1
    assert contents[0] == "what remotes exist?"
    # Tool I/O precedes the reply it informed.
    assert any("Tool result" in c for c in contents[:-1])

    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM llm_sessions WHERE id = $1", session["id"])


@pytest.mark.asyncio
async def test_replay_messages_keeps_turns_without_events_verbatim(db_pool, test_user):
    """Pre-capture turns have no event rows; their persisted text must survive."""
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Legacy turn",
    )
    await repo.add_message(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        role="user", content="old question",
    )
    await repo.add_message(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        role="assistant", content="old answer",
    )

    replay = await repo.replay_messages(
        session["id"], test_user["organization_id"], user_id=test_user["id"]
    )

    assert [m["content"] for m in replay] == ["old question", "old answer"]
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM llm_sessions WHERE id = $1", session["id"])


@pytest.mark.asyncio
async def test_replay_messages_caps_tool_payloads(db_pool, test_user):
    """A huge tool payload must not consume the whole context window."""
    repo = LLMSessionRepository(db_pool)
    session = await repo.create_session(
        org_id=test_user["organization_id"],
        user_id=test_user["id"],
        kind="chat",
        title="Big payload",
    )
    turn_id = "22222222-2222-2222-2222-222222222222"
    await repo.add_message(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        role="user", content="write a big file", turn_id=turn_id,
    )
    await repo.add_event(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        turn_id=turn_id, turn_seq=1, event_type="tool_call", tool_name="edit",
        tool_input={"content": "x" * 50000},
    )
    await repo.add_event(
        session["id"], org_id=test_user["organization_id"], user_id=test_user["id"],
        turn_id=turn_id, turn_seq=2, event_type="tool_result", tool_name="edit",
        tool_output="y" * 50000,
    )

    replay = await repo.replay_messages(
        session["id"], test_user["organization_id"], user_id=test_user["id"]
    )
    for entry in replay:
        assert len(entry["content"]) < 6000, entry["content"][:80]
    assert any("truncated at" in m["content"] for m in replay)

    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM llm_sessions WHERE id = $1", session["id"])


def test_replay_char_budget_scales_with_the_model_window():
    """A fixed row count is arbitrary; the model's own window is the limit.

    200 short messages underfill a 1M-token model and 200 long ones overflow a
    32k one, so the budget must derive from the window — with headroom for the
    system prompt, tool schemas, the current turn, and the answer.
    """
    from lucent.db.llm_sessions import (
        _DEFAULT_REPLAY_CONTEXT_TOKENS,
        replay_char_budget,
    )

    small = replay_char_budget(128_000)
    large = replay_char_budget(1_048_576)
    unknown = replay_char_budget(0)

    assert small < large
    assert unknown == replay_char_budget(_DEFAULT_REPLAY_CONTEXT_TOKENS)
    # Three quarters of the window, at 4 chars/token.
    assert small == int(128_000 * 0.75) * 4


def test_fit_char_budget_keeps_the_newest_messages():
    """Budgeting must drop old rows, never recent ones.

    ``list_messages`` always returns chronological order, so walking it forward
    would spend the budget on the oldest part of the conversation and truncate
    the very turn being answered.
    """
    from lucent.db.llm_sessions import _fit_char_budget

    messages = [{"content": "OLD" * 10}, {"content": "MID" * 10}, {"content": "NEW" * 10}]
    kept = _fit_char_budget(messages, 60)

    assert [m["content"] for m in kept] == ["MID" * 10, "NEW" * 10]


def test_trim_to_user_turn_removes_old_orphan_assistant_rows():
    """Replay must not open on the model's own words with no question.

    An orphaned assistant row at the window's old edge is what makes a model
    report "the first message I see is from me".
    """
    from lucent.db.llm_sessions import _trim_to_user_turn

    messages = [
        {"role": "assistant", "content": "orphan"},
        {"role": "assistant", "content": "orphan2"},
        {"role": "user", "content": "the real start"},
        {"role": "assistant", "content": "reply"},
    ]
    trimmed = _trim_to_user_turn(messages)

    assert trimmed[0]["role"] == "user"
    assert [m["content"] for m in trimmed] == ["the real start", "reply"]
