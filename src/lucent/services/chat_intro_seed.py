"""Exactly-once seeding of the first-chat greeting.

The copy lives in :mod:`lucent.services.chat_intro_message`, which stays pure
(no imports, no I/O, no database access). This module is the write path: it
picks the honest copy variant for the user, then asks the session repository to
create the first chat session and persist the greeting under a per-user lock.

Nothing here calls a model. The greeting is durable, deterministic text, so the
first impression survives a provider outage and costs no latency.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from lucent.db.llm_sessions import LLMSessionRepository
from lucent.logging import get_logger
from lucent.services import chat_intro_message as intro

logger = get_logger("chat.intro_seed")

# Metadata kind that marks the greeting as a seeded transcript row rather than
# a model reply. Rendered like any other assistant message; never a turn.
INTRO_MESSAGE_KIND = "onboarding_intro"


def auto_profile_stub(user: dict[str, Any]) -> str:
    """The individual-memory text ``UserRepository`` writes at account creation.

    Accounts get an individual memory immediately, so "a profile memory exists"
    does not mean the profile says anything useful. The auto-generated content
    is name + contact details only; anything else was written for a reason.
    Keep this in step with ``UserRepository._create_individual_memory_for_user``.
    """
    name = (
        user.get("display_name") or user.get("email") or user.get("external_id") or "Unknown User"
    )
    content = f"Individual memory for {name}."
    if user.get("email"):
        content += f" Contact: {user['email']}."
    return content


def has_meaningful_profile(user: dict[str, Any], memory: dict[str, Any] | None) -> bool:
    """Whether the individual memory holds real detail about this person.

    A freshly created account always has the auto-generated stub, so the stub
    itself must not count. Structured profile fields (preferences, interaction
    history, relationship, organization) count even when the free-text content
    is unchanged.
    """
    if not memory:
        return False
    content = str(memory.get("content") or "").strip()
    if content and content != auto_profile_stub(user):
        return True
    metadata = memory.get("metadata")
    if not isinstance(metadata, dict):
        return False
    if metadata.get("preferences") or metadata.get("interaction_history"):
        return True
    return bool(metadata.get("relationship") or metadata.get("organization"))


def select_intro_text(user: dict[str, Any], memory: dict[str, Any] | None) -> str:
    """Return the greeting variant that is honest for this user's profile."""
    if has_meaningful_profile(user, memory):
        return intro.INTRO_TEXT_WITH_MEMORY
    return intro.INTRO_TEXT


async def _load_profile_memory(
    pool: Any, *, user_id: str, organization_id: str
) -> dict[str, Any] | None:
    """Read the user's individual memory. Failure degrades to blank slate."""
    from lucent.db.memory import MemoryRepository

    try:
        return await MemoryRepository(pool).get_individual_memory_for_user(
            UUID(user_id), organization_id
        )
    except Exception:  # noqa: BLE001 — copy selection must never block chat
        logger.warning(
            "Could not read the profile memory for the intro variant; "
            "falling back to the blank-slate greeting",
            exc_info=True,
        )
        return None


async def ensure_first_chat_intro(pool: Any, *, user: dict[str, Any]) -> dict[str, Any]:
    """Open the caller's first chat with Lucent's greeting, exactly once.

    Returns ``{"session": <session detail>, "seeded": bool}``. The session
    detail already contains the greeting in ``messages``, so a caller that
    renders the payload needs no second round trip. ``seeded`` is true only on
    the call that wrote the greeting; later calls are no-ops that return the
    same session.

    Existing users with any prior conversation are returned untouched and are
    never backfilled.
    """
    org_id = str(user["organization_id"])
    user_id = str(user["id"])

    profile = await _load_profile_memory(pool, user_id=user_id, organization_id=org_id)
    text = select_intro_text(user, profile)
    repo = LLMSessionRepository(pool)
    session_id, seeded = await repo.ensure_first_chat_intro(
        org_id=org_id,
        user_id=user_id,
        content=text,
        message_metadata={
            "kind": INTRO_MESSAGE_KIND,
            "intro_version": intro.VERSION,
        },
    )
    session = await repo.get_session_detail(
        session_id,
        org_id,
        user_id=user_id,
        include_events=False,
    )
    return {"session": session, "seeded": seeded}
