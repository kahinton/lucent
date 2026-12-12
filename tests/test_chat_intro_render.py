"""The seeded first-chat greeting renders as an ordinary Lucent message.

The backend (task 2) stores the greeting as a real ``assistant`` row in a real
session, tagged ``metadata.kind = "onboarding_intro"``. This module pins the
render half of that contract:

* the bare ``/chat`` surface is what opens the greeting, exactly once;
* a ``/chat/<id>`` refresh server-renders no hero, so the greeting paints from
  the persisted transcript with no flash-and-replace;
* the greeting goes through the *shared* transcript renderer and the *shared*
  assistant row — the same component, speaker side and spacing as any reply —
  and never through bespoke onboarding chrome;
* a conversation that already has a user turn is never mistaken for the intro.

Where a JavaScript runtime is available (macOS ``osascript``), the real
``appendAssistantMessage`` from ``chat-message-ui.js`` is executed against the
real greeting copy so the rendered markup is asserted, not just its source.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = ROOT / "src" / "lucent" / "web" / "templates"
CHAT_TEMPLATE = TEMPLATES_DIR / "chat.html"
MESSAGE_UI = ROOT / "src" / "lucent" / "web" / "static" / "chat-message-ui.js"


# ── Template render helpers ────────────────────────────────────────────────


class _RequestState:
    csp_nonce = "test-nonce"
    user_interaction_count = 0
    capability_consent_count = 0
    definition_proposal_count = 0
    pending_approval_count = 0
    sandbox_proposal_count = 0
    user_file_unseen_count = 0


class _RequestUrl:
    path = "/chat"


class _Request:
    state = _RequestState()
    url = _RequestUrl()


class _User:
    id = "user-1"
    email = "kyle@example.test"
    display_name = "Kyle"
    organization_id = "org-1"


@pytest.fixture(scope="module")
def env() -> Environment:
    environment = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html"]),
    )
    environment.globals["static_version"] = lambda _path: "test"
    environment.globals["csrf_field_name"] = "csrf_token"
    environment.globals["deployment_label"] = "Lucent"
    return environment


def _render_chat(env: Environment, session_id: str | None) -> str:
    return env.get_template("chat.html").render(
        request=_Request(),
        session_id=session_id,
        user=_User(),
        pending_approval_count=0,
        pending_approvals=[],
        chat_active_goal_count=0,
        chat_goal_cards=[],
        daemon_status_label="Online",
        daemon_status_level="online",
        active_project=None,
        capability_consent_count=0,
        definition_proposal_count=0,
        sandbox_proposal_count=0,
        user_file_unseen_count=0,
    )


def _message_area_before_script(html: str) -> str:
    """The server-rendered messages area only.

    The inline script also contains hero markup (``clearConversation`` rebuilds
    it), so a whole-page substring check cannot tell server-rendered markup from
    a JS string literal. Slice from ``#messages`` to the inline script.
    """
    start = html.index('id="messages"')
    end = html.index("<script", start)
    return html[start:end]


def _function_body(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    end = source.index("\n}", start) + 2
    return source[start:end]


# ── The bare /chat surface opens the greeting ──────────────────────────────


def test_bare_chat_renders_the_hero_and_bootstraps_the_first_session(
    env: Environment,
) -> None:
    html = _render_chat(env, session_id=None)
    messages = _message_area_before_script(html)

    # The empty state is the floor on a brand-new visit while the greeting is
    # fetched; the shell starts centred.
    assert 'id="empty-state"' in messages
    assert "lucent_logo_v2.svg" in messages
    assert 'class="chat-container empty-mode"' in html

    # The greeting is opened through the idempotent first-session endpoint.
    assert "openFirstChatIntro" in html
    assert "/api/chat/sessions/first" in html
    # ...and only when there is no session in the URL already.
    assert (
        "if (conversation.state.sessionId) {\n"
        "        await loadSession(conversation.state.sessionId);\n"
        "    } else {\n"
        "        openedIntro = await openFirstChatIntro();"
    ) in html


def test_session_url_renders_no_hero_so_a_refresh_cannot_flash(
    env: Environment,
) -> None:
    """A conversation URL paints its rows from the API alone.

    Before this, ``#empty-state`` was server-rendered on every page and cleared
    a fetch later, so a refresh of a seeded conversation flashed the hero before
    the greeting appeared. The hero belongs to the bare surface only.
    """
    html = _render_chat(env, session_id="session-1")
    messages = _message_area_before_script(html)

    assert 'id="empty-state"' not in messages
    assert "lucent_logo_v2.svg" not in messages
    assert 'class="chat-container empty-mode"' not in html


# ── The greeting is the ordinary assistant component ───────────────────────


def test_greeting_is_rendered_through_the_shared_transcript_path() -> None:
    template = CHAT_TEMPLATE.read_text()
    ui = MESSAGE_UI.read_text()
    opener = _function_body(template, "openFirstChatIntro")

    # The opener adopts the session and delegates rendering; it builds no
    # markup of its own. That is what keeps the greeting from becoming a
    # banner, modal, callout or other system chrome.
    assert "renderSessionMessages(session.messages || [], session.events || [])" in opener
    assert "innerHTML" not in opener
    assert "class=" not in opener
    for chrome in ("banner", "callout", "modal", "badge", "dismiss", "onboarding-"):
        assert chrome not in opener.lower()

    # renderSessionMessages -> controller renderTranscript -> shared renderer.
    assert "conversation.renderTranscript(messages, events);" in template
    assert "LucentChatMessageUI.renderTranscript(cfg.messagesEl, messages, events," in ui

    # The shared renderer sends every non-user row through one builder.
    assert "const row = appendAssistantMessage(container, msg.content || '');" in ui
    assert "function appendAssistantMessage(container, text, options) {" in ui
    assert "const assistantEl = createAssistantMessage(container, options);" in ui
    assert "fillAssistantMessage(assistantEl, text);" in ui

    # No renderer branch keys off the seed kind: the row is not special-cased
    # into a bespoke component anywhere in the browser code.
    assert "onboarding_intro" not in ui
    assert ui.count("onboarding_intro") == 0


def test_assistant_row_markup_is_the_shared_one() -> None:
    ui = MESSAGE_UI.read_text()

    # Same outer row, same speaker side and spacing as any reply.
    assert "div.className = 'msg-enter chat-assistant-bg px-6 py-5';" in ui
    assert '<div class="assistant-response max-w-3xl mx-auto">' in ui
    assert (
        '<div class="assistant-content text-sm text-gray-800 leading-relaxed '
        'prose prose-sm prose-gray max-w-none">'
    ) in ui

    # Assistant rows are left-aligned content blocks, not centred chrome. The
    # user bubble is the only right-aligned bubble.
    assert "'msg-enter px-6 py-4'" in ui
    assert "chat-user-bubble max-w-[75%]" in ui
    # A background event is stored as a user-role row but is not the person
    # speaking, so it must not render in their bubble.
    assert "metadata.kind === 'system_event'" in ui


def test_intro_is_only_adopted_while_it_is_still_the_whole_conversation() -> None:
    template = CHAT_TEMPLATE.read_text()
    guard = _function_body(template, "isSeededIntroSession")
    opener = _function_body(template, "openFirstChatIntro")

    # A user turn ends the intro: an established conversation is never pulled
    # out from under the hero on a plain visit to /chat.
    assert "if (visible.some(m => m.role === 'user')) return false;" in guard
    # The seed marker is what qualifies the row.
    assert "m.metadata.kind === 'onboarding_intro'" in guard
    assert "if (!data.seeded && !isSeededIntroSession(session)) return false;" in opener

    # The greeting is adopted as the active session, so the next reply streams
    # into this same thread rather than a new one.
    assert "state.sessionId = session.id;" in opener
    assert "conversation.setSessionId(session.id);" in opener
    # A reload lands on the conversation URL, where loadSession paints the
    # same transcript the greeting was just rendered from.
    assert "history.replaceState(null, '', `/chat/${session.id}`);" in opener
    # A send racing the first-session request wins the surface.
    assert "if (state.sessionId) return false;" in opener


def test_messages_are_ordered_by_sequence_before_any_user_turn() -> None:
    """Chronology comes from the transcript order, not from a special case."""
    ui = MESSAGE_UI.read_text()
    repo = (ROOT / "src" / "lucent" / "db" / "llm_sessions.py").read_text()

    # The renderer walks the API's rows in order.
    assert "for (const msg of visible) {" in ui
    # The API returns them oldest-first by sequence: the query orders by
    # m.sequence, ascending by default (newest_first flips the window to the
    # tail and the rows are re-reversed before returning).
    assert 'f"ORDER BY m.sequence {order} "' in repo
    assert 'order = "DESC" if newest_first else "ASC"' in repo
    assert "return list(reversed(messages)) if newest_first else messages" in repo


def test_greeting_is_read_from_its_first_line_on_load_and_refresh() -> None:
    """A long greeting must not open scrolled to its last paragraph.

    The shared renderer scrolls to the bottom, which suits an ongoing
    conversation. On a phone that would drop the reader into the middle of the
    greeting, so the intro-only case resets the transcript to the top on both
    paths: the first-load fetch and the conversation-URL refresh.
    """
    template = CHAT_TEMPLATE.read_text()
    opener = _function_body(template, "openFirstChatIntro")
    loader = _function_body(template, "loadSession")
    helper = _function_body(template, "scrollTranscriptToStart")

    assert "if (isSeededIntroSession(session)) scrollTranscriptToStart();" in opener
    assert "if (isSeededIntroSession(session)) scrollTranscriptToStart();" in loader
    assert "messages.scrollTop = 0;" in helper


def test_composer_is_focused_after_the_greeting_is_resolved() -> None:
    template = CHAT_TEMPLATE.read_text()
    opener_at = template.index("openedIntro = await openFirstChatIntro();")
    focus_at = template.index("if (input) input.focus();")

    assert opener_at < focus_at
    # The composer is never disabled while the greeting is fetched; the hero is
    # the floor on failure and the greeting never blocks sending.
    opener = _function_body(template, "openFirstChatIntro")
    assert "disabled" not in opener
    assert "return true;" in opener


# ── Real rendered markup (JavaScriptCore via osascript) ────────────────────

OSASCRIPT = shutil.which("osascript")


def _render_assistant_markup(text: str) -> dict[str, str]:
    """Execute the real ``appendAssistantMessage`` and capture its markup.

    A minimal DOM shim stands in for the browser; the component code is loaded
    unchanged, so the classes asserted below are the ones a real reply gets.
    osascript sends ``console.log`` output to stderr.
    """
    sys.path.insert(0, str(ROOT / "src"))

    shim = r"""
var window = this;
function _esc(v){
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
function _mk(tag){
  var el = {
    tagName: tag, className: '', id: '', _html: '', _content: null,
    classList: {
      add: function(){}, remove: function(){}, contains: function(){ return false; }
    },
    setAttribute: function(){},
    appendChild: function(c){ (this.children = this.children || []).push(c); },
    querySelector: function(sel){
      if (sel === '.assistant-content') {
        if (!this._content) this._content = _mk('div');
        return this._content;
      }
      return null;
    }
  };
  Object.defineProperty(el, 'innerHTML', {
    get: function(){ return this._html; },
    set: function(v){ this._html = String(v); }
  });
  Object.defineProperty(el, 'textContent', {
    get: function(){ return this._text || ''; },
    set: function(v){ this._text = String(v); this._html = _esc(v); }
  });
  return el;
}
var document = {
  createElement: _mk,
  getElementById: function(){ return null; },
  addEventListener: function(){}
};
"""
    script = (
        shim
        + "\n"
        + MESSAGE_UI.read_text()
        + "\nvar container = document.createElement('div');\n"
        + "var row = window.LucentChatMessageUI.appendAssistantMessage(container, "
        + json.dumps(text)
        + ");\n"
        + "console.log(JSON.stringify({row: row.innerHTML, content: row._content.innerHTML}));\n"
    )
    result = subprocess.run(
        [OSASCRIPT, "-l", "JavaScript", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for stream in (result.stdout, result.stderr):
        for line in stream.splitlines():
            if line.strip().startswith('{"row"'):
                payload = json.loads(line)
                assert payload["content"], "the assistant content was never filled"
                return payload
    raise AssertionError(f"no markup captured; stderr={result.stderr!r}")


@pytest.mark.skipif(OSASCRIPT is None, reason="needs a JavaScript runtime (osascript)")
@pytest.mark.parametrize("variant", ["blank", "with_memory"])
def test_rendered_greeting_markup_is_an_ordinary_assistant_reply(variant: str) -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from lucent.services import chat_intro_message as intro  # noqa: PLC0415

    text = intro.INTRO_TEXT if variant == "blank" else intro.INTRO_TEXT_WITH_MEMORY
    markup = _render_assistant_markup(text)
    row, content = markup["row"], markup["content"]

    # The shared assistant component, byte-for-byte.
    assert 'class="assistant-response max-w-3xl mx-auto"' in row
    assert "assistant-content text-sm text-gray-800 leading-relaxed prose" in row
    # Markdown paragraphs, not a banner block. The blank-slate variant also
    # carries bold emphasis; the short "we already know each other" variant
    # deliberately does not.
    assert content.count("<p") >= 1
    assert "<p>" in content
    if variant == "blank":
        assert "<strong" in content
    for forbidden in ("<h1", "<h2", "<h3", "<h4", "<ul", "<li", "<hr", "<table", "<a "):
        assert forbidden not in content

    # No onboarding chrome in the rendered row.
    lowered = (row + content).lower()
    for chrome in ("onboarding", "banner", "callout", "modal", "badge", "dismiss", "<button"):
        assert chrome not in lowered
