"""Deterministic first-chat greeting copy.

A new user's first conversation opens with this text as an ordinary assistant
message. It is curated, not generated: no model call, no per-user wording, so
every instance gives the same first impression and every copy change is a
deliberate, reviewable edit.

Two variants live here because the user's profile decides which one is honest:

* ``INTRO_TEXT`` — nothing meaningful is known about the user yet.
* ``INTRO_TEXT_WITH_MEMORY`` — the profile already holds real detail, so the
  greeting acknowledges it and asks what to add instead of starting over.

Keep this module pure: no I/O, no database access, and no imports, so a seed
path can read it without side effects.
"""

# Bump whenever the wording changes, so the revision is visible in review and
# tests can pin the copy generation.
VERSION = "1"

# Sanity budget for callers that persist this as a chat message. The copy is a
# short greeting, not an essay; tests enforce the bound.
MAX_INTRO_CHARS = 4000

# Nothing meaningful is known about the user yet.
INTRO_TEXT = "\n\n".join(
    (
        "Hey — I'm Lucent. Welcome.",
        (
            "I'm not a search box with a chat window around it. "
            "I remember things, I learn as we go."
        ),
        (
            "I can take real work off your hands: look into something properly, "
            "write and edit, plan a project, dig through data, build and fix "
            "software, or chase down a problem in the background while you get "
            "on with your day."
        ),
        "If you can describe it, it's usually worth asking me about.",
        "Three things worth knowing up front:",
        (
            "**I have lasting memory.** Tell me something once — how you like to "
            "work, what you're building, what you'd rather never see again — and "
            "it stays with me."
        ),
        (
            "**Work can keep going after you close the window.** Ask me to see "
            "something through and it comes back here when it's done, even if "
            "you've put your phone away."
        ),
        "**I'd rather tell you I can't than pretend I can.**",
        (
            "Now the part I actually care about: who are you, and what are you "
            "hoping to get out of this?"
        ),
        (
            "Your work, whatever you're building, whatever's currently annoying "
            "you, the thing you've been meaning to get to for months — any of it "
            "helps me be useful instead of generically competent."
        ),
        "No wrong answers, and you can always tell me more later.",
    )
)

# The profile already holds meaningful detail, so do not ask from scratch.
INTRO_TEXT_WITH_MEMORY = "\n\n".join(
    (
        "Hey — I'm Lucent. We're not starting from scratch.",
        (
            "I already have some of the important parts: who you are, how you "
            "like to work, and the things you'd rather I leave alone. I'll keep "
            "building on that."
        ),
        (
            "So what's new, or what would you like me to know better? A change "
            "in direction, something you're working on now, a detail I got "
            "wrong — a sentence is plenty. I'll take it from there."
        ),
        (
            "And the same rule as always: I'd rather tell you I can't than "
            "pretend I can."
        ),
    )
)

# Every greeting variant, for tests and callers that need to enumerate them.
INTRO_VARIANTS = (INTRO_TEXT, INTRO_TEXT_WITH_MEMORY)
