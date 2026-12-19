"""The daemon's effective background models must be visible in its log.

``requests.review_model`` and ``chat.intro_summary_model`` are independent
settings that can silently diverge from ``models.default_model``; when they do,
the only trace used to be in the database. ``_log_effective_background_models``
emits one line on startup and one per change, and stays silent in between so
the per-cycle settings refresh cannot spam the log.
"""

import daemon.daemon as daemon_module


def _stub_models(
    monkeypatch,
    *,
    default: str,
    daemon: str,
    review: str,
    intro_summary: str,
) -> None:
    monkeypatch.setattr(
        daemon_module.runtime_settings, "default_model_id", lambda **kwargs: default
    )
    monkeypatch.setattr(
        daemon_module.runtime_settings,
        "chat_intro_summary_model_id",
        lambda **kwargs: intro_summary,
    )
    monkeypatch.setattr(daemon_module, "MODEL", daemon)
    monkeypatch.setattr(daemon_module, "REQUEST_REVIEW_MODEL", review)


def test_logs_once_then_stays_silent_until_a_model_changes(monkeypatch):
    logged: list[str] = []
    monkeypatch.setattr(
        daemon_module,
        "log",
        lambda message, level="INFO", **kwargs: logged.append(message),
    )
    monkeypatch.setattr(daemon_module, "_LOGGED_BACKGROUND_MODELS", None)

    _stub_models(
        monkeypatch,
        default="glm-5.3-flash:cloud",
        daemon="glm-5.3-flash:cloud",
        review="glm-5.3-flash:cloud",
        intro_summary="glm-5.3-flash:cloud",
    )

    daemon_module._log_effective_background_models()
    daemon_module._log_effective_background_models()

    assert logged == [
        "Effective background models: default=glm-5.3-flash:cloud, "
        "daemon=glm-5.3-flash:cloud, review=glm-5.3-flash:cloud, "
        "intro_summary=glm-5.3-flash:cloud"
    ]

    _stub_models(
        monkeypatch,
        default="glm-5.3-flash:cloud",
        daemon="glm-5.3-flash:cloud",
        review="gemma4:31b-cloud",
        intro_summary="glm-5.3-flash:cloud",
    )
    daemon_module._log_effective_background_models()

    assert len(logged) == 2
    assert "review=gemma4:31b-cloud" in logged[1]


def test_unset_models_are_rendered_explicitly(monkeypatch):
    logged: list[str] = []
    monkeypatch.setattr(
        daemon_module,
        "log",
        lambda message, level="INFO", **kwargs: logged.append(message),
    )
    monkeypatch.setattr(daemon_module, "_LOGGED_BACKGROUND_MODELS", None)

    _stub_models(
        monkeypatch,
        default="glm-5.3-flash:cloud",
        daemon="glm-5.3-flash:cloud",
        review="",
        intro_summary="",
    )

    daemon_module._log_effective_background_models()

    assert logged == [
        "Effective background models: default=glm-5.3-flash:cloud, "
        "daemon=glm-5.3-flash:cloud, review=<unset>, intro_summary=<unset>"
    ]
