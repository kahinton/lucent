"""The first-chat greeting is fixed, versioned, and safe for the renderer.

The copy renders through the browser's markdown pipeline (``renderMarkdown``
in ``chat-message-ui.js``): blank lines become paragraphs, ``**...**`` becomes
bold, and a line starting with ``#``, ``- ``, or ``---`` would become a
heading, list item, or rule. These tests pin those contracts without pinning
the prose, so the copy can be revised by bumping ``VERSION``.
"""

from __future__ import annotations

import re

import pytest

from lucent.services import chat_intro_message as intro

# Nouns that belong to the implementation, not the greeting. A user should
# never have to learn our internal names to say hello.
FORBIDDEN_TERMS = (
    "request",
    "daemon",
    "task plan",
    "mcp",
    "skill",
    "agent definition",
    "workflow",
    "memory server",
)

# Mobile-first: every rendered paragraph stays scannable on a narrow screen.
MAX_PARAGRAPH_CHARS = 400


def _variants() -> list[tuple[str, str]]:
    return [
        ("intro", intro.INTRO_TEXT),
        ("with_memory", intro.INTRO_TEXT_WITH_MEMORY),
    ]


def test_module_exposes_copy_and_version():
    assert isinstance(intro.VERSION, str)
    assert intro.VERSION.strip()
    assert intro.VERSION == intro.VERSION.strip()
    assert isinstance(intro.INTRO_TEXT, str)
    assert isinstance(intro.INTRO_TEXT_WITH_MEMORY, str)


def test_both_variants_are_distinct_and_nonempty():
    assert intro.INTRO_TEXT.strip()
    assert intro.INTRO_TEXT_WITH_MEMORY.strip()
    assert intro.INTRO_TEXT != intro.INTRO_TEXT_WITH_MEMORY
    assert intro.INTRO_VARIANTS == (
        intro.INTRO_TEXT,
        intro.INTRO_TEXT_WITH_MEMORY,
    )


@pytest.mark.parametrize("name,text", _variants())
def test_variant_length_is_bounded(name, text):
    assert len(text) <= intro.MAX_INTRO_CHARS, name
    paragraphs = text.split("\n\n")
    assert len(paragraphs) >= 3, name
    assert all(paragraph.strip() for paragraph in paragraphs), name
    longest = max(len(paragraph) for paragraph in paragraphs)
    assert longest <= MAX_PARAGRAPH_CHARS, (name, longest)


@pytest.mark.parametrize("name,text", _variants())
def test_no_internal_vocabulary_leaks(name, text):
    lowered = text.lower()
    leaked = [term for term in FORBIDDEN_TERMS if term in lowered]
    assert leaked == [], f"{name} leaks internal vocabulary: {leaked}"


@pytest.mark.parametrize("name,text", _variants())
def test_renderer_safe_markdown(name, text):
    # The renderer splits paragraphs on blank lines; a lone newline would be
    # collapsed to a space, so paragraphs are the only intended break.
    assert "\n" not in text.replace("\n\n", ""), name

    # No raw HTML: DOMPurify would strip it, and the copy should not depend on
    # sanitizer behavior.
    assert "<" not in text and ">" not in text, name

    # No accidental headings, rules, or list items.
    for line in text.splitlines():
        assert not line.startswith(("#", "- ", "---")), (name, line)

    # Asterisks appear only as balanced **bold** spans.
    without_bold = re.sub(r"\*\*[^*]+\*\*", "", text)
    assert "*" not in without_bold, name
