"""Template-rendering tests for the guided provider setup page.

These render ``setup_wizard.html`` directly with Jinja, using the same state
shape ``wizard_payload()`` serializes, so each step's markup is exercised
without a database, a session, or a network probe. The live availability values
(Ollama reachable vs not detected) are supplied explicitly because the point of
the page is to state whatever the probe returned — never to assume.

The page is progressive enhancement: the template renders every panel and the
active one is the only one not marked ``hidden``. That is what these tests
assert, alongside the copy that keeps Ollama from being presented as a default.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "src" / "lucent" / "web" / "templates"
STEPS = ["provider", "credentials", "discover", "model", "finish"]


# ── Render helpers ─────────────────────────────────────────────────────────


class _RequestState:
    csp_nonce = "test-nonce"


class _Request:
    state = _RequestState()


@pytest.fixture(scope="module")
def env() -> Environment:
    environment = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html"]),
    )
    # Globals the shared template setup registers for every page.
    environment.globals["static_version"] = lambda _path: "test"
    environment.globals["csrf_field_name"] = "csrf_token"
    environment.globals["deployment_label"] = "Lucent"
    return environment


def _provider(
    provider_id: str,
    *,
    label: str | None = None,
    auth_kind: str = "api_key",
    group: str = "hosted",
    available: bool = False,
    status: str = "not_configured",
    detail: str = "",
    version: str | None = None,
    engines: tuple[str, ...] = ("langchain",),
    credential_configured: bool = False,
) -> dict:
    return {
        "id": provider_id,
        "label": label or provider_id.title(),
        "group": group,
        "auth_kind": auth_kind,
        "engines": list(engines),
        "discovery_kind": "ollama_tags" if provider_id == "ollama" else "openai_models",
        "discovery_supported": True,
        "credential_configured": credential_configured,
        "availability": {
            "available": available,
            "status": status,
            "detail": detail,
            "version": version,
        },
    }


def _ollama(*, available: bool, status: str, detail: str = "", version: str | None = None) -> dict:
    return _provider(
        "ollama",
        label="Ollama",
        auth_kind="none",
        group="local",
        available=available,
        status=status,
        detail=detail,
        version=version,
    )


def _openai(**overrides) -> dict:
    base = dict(label="OpenAI", auth_kind="api_key", detail="No credential is configured.")
    base.update(overrides)
    return _provider("openai", **base)


def _state(**overrides) -> dict:
    state = {
        "step": "provider",
        "steps": list(STEPS),
        "provider": None,
        "auth_kind": None,
        "engine": None,
        "base_url": None,
        "credential_verified": None,
        "credential_notice": None,
        "discovered_models": [],
        "discovery_error": None,
        "manual_entry_allowed": False,
        "selected_model": None,
        "completed": False,
        "result": None,
        "providers": [_ollama(available=True, status="reachable", version="0.40.0"), _openai()],
    }
    state.update(overrides)
    return state


def _render(env: Environment, state: dict) -> str:
    return env.get_template("setup_wizard.html").render(
        state=state,
        csrf_token="csrf-test-token",
        request=_Request(),
    )


def _section_tag(html: str, step: str) -> str:
    match = re.search(r'<section[^>]*data-panel="%s"[^>]*>' % re.escape(step), html)
    assert match is not None, f"no section for panel {step!r}"
    return match.group(0)


def _panel_visible(html: str, step: str) -> bool:
    return "hidden" not in _section_tag(html, step)


def _step_item_tag(html: str, step: str) -> str:
    match = re.search(r'<li[^>]*data-step-item="%s"[^>]*>' % re.escape(step), html)
    assert match is not None, f"no stepper item for {step!r}"
    return match.group(0)


# ── Provider step ──────────────────────────────────────────────────────────


class TestProviderStep:
    def test_provider_is_the_first_and_only_visible_panel(self, env):
        html = _render(env, _state(step="provider"))
        assert _panel_visible(html, "provider")
        for later in ("credentials", "discover", "model", "finish", "done"):
            assert not _panel_visible(html, later)

    def test_ollama_sits_alongside_api_providers(self, env):
        html = _render(env, _state(step="provider"))
        assert 'data-provider="ollama"' in html
        assert 'data-provider="openai"' in html
        # Ollama is described by its probe result, never preselected.
        assert "never assumed" in html
        assert "checked" not in re.search(
            r'<div class="provider-row p-3" data-provider-row="ollama">.*?</div>\s*</div>',
            html,
            re.S,
        ).group(0)

    def test_ollama_available_states_version_plainly(self, env):
        html = _render(
            env,
            _state(
                step="provider",
                providers=[_ollama(available=True, status="reachable", version="0.40.0")],
            ),
        )
        assert "Available" in html
        assert "Ollama v0.40.0" in html

    def test_ollama_not_detected_branch_explains_what_to_do(self, env):
        html = _render(
            env,
            _state(
                step="provider",
                providers=[
                    _ollama(
                        available=False,
                        status="not_installed",
                        detail="Ollama could not be reached (ConnectError).",
                    )
                ],
            ),
        )
        assert "Not detected" in html
        assert "Install Ollama and start it" in html
        assert "or choose a hosted provider" in html
        # It must not claim availability it did not observe.
        assert "Ollama v" not in html
        assert "Available" not in html

    def test_ollama_not_running_branch_points_at_the_endpoint(self, env):
        html = _render(
            env,
            _state(
                step="provider",
                base_url="http://localhost:11434",
                providers=[
                    _ollama(
                        available=False,
                        status="not_running",
                        detail="No response from Ollama within 1.5s.",
                    )
                ],
            ),
        )
        assert "Not detected" in html
        assert "Start Ollama, then refresh" in html
        assert "http://localhost:11434" in html

    def test_api_provider_needing_a_key_says_so(self, env):
        html = _render(env, _state(step="provider", providers=[_openai()]))
        assert "Needs an API key in the next step." in html
        assert "Key configured" not in html

    def test_configured_api_provider_is_marked(self, env):
        html = _render(
            env,
            _state(
                step="provider",
                providers=[
                    _openai(
                        available=True,
                        status="configured",
                        credential_configured=True,
                    )
                ],
            ),
        )
        assert "Key configured" in html


# ── Credentials step ───────────────────────────────────────────────────────


class TestCredentialsStep:
    def test_key_step_renders_only_when_the_provider_needs_one(self, env):
        needs_key = _render(
            env,
            _state(step="credentials", provider="openai", auth_kind="api_key", engine="langchain"),
        )
        assert _panel_visible(needs_key, "credentials")
        assert "hidden" not in _step_item_tag(needs_key, "credentials")

        no_key = _render(
            env,
            _state(step="discover", provider="ollama", auth_kind="none", engine="langchain"),
        )
        assert not _panel_visible(no_key, "credentials")
        assert "hidden" in _step_item_tag(no_key, "credentials")

    def test_key_input_is_masked_and_not_echoed(self, env):
        html = _render(
            env,
            _state(
                step="credentials",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                credential_verified=True,
            ),
        )
        assert 'type="password"' in html
        assert 'name="api_key"' in html
        # The serialized state the page script reads carries no key field, and
        # no input is pre-filled with a value.
        blob = re.search(
            r'<script type="application/json" id="wizard-state">(.*?)</script>', html, re.S
        ).group(1)
        assert "api_key" not in json.loads(blob)
        assert 'value="sk-' not in html
        assert "never shown again" in html

    def test_inline_error_region_is_present(self, env):
        html = _render(
            env,
            _state(step="credentials", provider="openai", auth_kind="api_key", engine="langchain"),
        )
        assert "data-credentials-error" in html
        assert 'role="alert"' in html


# ── Discovery step ─────────────────────────────────────────────────────────


class TestDiscoveryStep:
    def test_failure_offers_retry_and_manual_entry(self, env):
        html = _render(
            env,
            _state(
                step="discover",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                discovery_error={"kind": "network", "message": "could not reach provider"},
                manual_entry_allowed=True,
            ),
        )
        assert _panel_visible(html, "discover")
        assert "could not reach provider" in html
        assert "Find models" in html
        assert "Enter a model id manually" in html
        assert "data-manual-form" in html
        assert "data-manual-wrap" in html
        # The manual fallback is not hidden when discovery failed.
        wrap = re.search(r'<div[^>]*data-manual-wrap[^>]*>', html).group(0)
        assert "hidden" not in wrap

    def test_manual_fallback_is_hidden_on_a_fresh_discovery(self, env):
        html = _render(
            env,
            _state(step="discover", provider="ollama", auth_kind="none", engine="langchain"),
        )
        wrap = re.search(r'<div[^>]*data-manual-wrap[^>]*>', html).group(0)
        assert "hidden" in wrap


# ── Model picker ───────────────────────────────────────────────────────────


class TestModelStep:
    def _models(self) -> list[dict]:
        return [
            {"id": "gpt-4o", "label": "GPT-4o", "context_window": 128000},
            {"id": "gpt-4o-mini", "label": "GPT-4o mini", "context_window": 128000},
            {"id": "o3-mini", "label": "o3 mini", "context_window": 200000},
        ]

    def test_models_and_search_filter_render(self, env):
        html = _render(
            env,
            _state(
                step="model",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                discovered_models=self._models(),
            ),
        )
        assert _panel_visible(html, "model")
        for model in self._models():
            assert f'data-model-id="{model["id"]}"' in html
        assert "data-model-search" in html
        assert "Filter models" in html
        assert '<span data-model-count>3</span> models discovered.' in html

    def test_recommended_option_is_marked_once(self, env):
        html = _render(
            env,
            _state(
                step="model",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                discovered_models=self._models(),
            ),
        )
        assert html.count("Recommended") == 1
        recommended_row = re.search(
            r'<label class="model-row[^"]*"[^>]*data-model-id="gpt-4o".*?</label>', html, re.S
        )
        assert recommended_row is not None
        assert "Recommended" in recommended_row.group(0)

    def test_selected_model_is_preserved_on_back(self, env):
        html = _render(
            env,
            _state(
                step="model",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                discovered_models=self._models(),
                selected_model={"id": "gpt-4o-mini", "label": "GPT-4o mini"},
            ),
        )
        row = re.search(
            r'<label class="model-row[^"]*"[^>]*data-model-id="gpt-4o-mini".*?</label>',
            html,
            re.S,
        )
        assert row is not None
        assert "checked" in row.group(0)


# ── Finish and done ────────────────────────────────────────────────────────


class TestFinishAndDone:
    def test_finish_summarizes_before_writing(self, env):
        html = _render(
            env,
            _state(
                step="finish",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                selected_model={"id": "gpt-4o", "label": "GPT-4o"},
            ),
        )
        assert _panel_visible(html, "finish")
        assert "Review and activate" in html
        assert "data-finish-button" in html
        assert "Activate provider" in html
        assert "gpt-4o" in html
        assert "OpenAI" in html

    def test_done_reports_the_result(self, env):
        html = _render(
            env,
            _state(
                step="done",
                provider="openai",
                auth_kind="api_key",
                engine="langchain",
                completed=True,
                result={
                    "provider": "openai",
                    "engine": "langchain",
                    "model_id": "gpt-4o",
                },
            ),
        )
        assert _panel_visible(html, "done")
        assert "Provider configured" in html
        assert "gpt-4o" in html
        assert "Go to dashboard" in html


# ── Progress ───────────────────────────────────────────────────────────────


class TestProgress:
    def test_every_step_label_is_rendered_with_the_current_one_active(self, env):
        html = _render(
            env,
            _state(step="model", provider="openai", auth_kind="api_key", engine="langchain"),
        )
        for label in ("Provider", "Credentials", "Find models", "Choose model", "Activate"):
            assert label in html
        active = _step_item_tag(html, "model")
        # The active step's dot uses the light primary treatment.
        assert "bg-primary-50" in active or "bg-primary-50" in html
        assert 'aria-label="Setup progress"' in html

    def test_credentials_step_is_part_of_progress_only_when_needed(self, env):
        with_key = _render(
            env,
            _state(step="model", provider="openai", auth_kind="api_key", engine="langchain"),
        )
        assert "hidden" not in _step_item_tag(with_key, "credentials")

        without_key = _render(
            env,
            _state(step="model", provider="ollama", auth_kind="none", engine="langchain"),
        )
        assert "hidden" in _step_item_tag(without_key, "credentials")

    def test_csrf_token_is_available_to_the_page_script(self, env):
        html = _render(env, _state(step="provider"))
        assert '<meta name="csrf-token" content="csrf-test-token">' in html
        assert 'id="wizard-state"' in html
        assert "/static/setup-wizard.js" in html


# ── Page-render glue ───────────────────────────────────────────────────────


class TestPageRenderGlue:
    def test_page_render_sets_the_wizard_and_csrf_cookies(self):
        """The first page load may create the server-side wizard, so the page
        response must carry its cookie or the next POST starts a new flow."""
        from starlette.requests import Request as StarletteRequest

        from lucent.web.routes.setup_wizard import _render_page

        class _State:
            token = "tok-123"

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/setup/wizard",
            "raw_path": b"/setup/wizard",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1234),
            "state": {"csp_nonce": "test-nonce"},
        }
        response = _render_page(
            StarletteRequest(scope),
            _state(step="provider"),
            state=_State(),
            fresh=True,
        )
        body = response.body.decode()
        assert response.status_code == 200
        assert body.lstrip().startswith("<!DOCTYPE html>")
        assert 'data-panel="provider"' in body
        cookies = " | ".join(response.headers.getlist("set-cookie"))
        assert "lucent_setup_wizard=tok-123" in cookies
        assert "lucent_csrf=" in cookies

