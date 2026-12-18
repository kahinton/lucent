"""Tests for ``lucent.cli.config``.

Covers source precedence (flags > environment > profile > built-in default),
XDG config path resolution, profile selection, credential redaction, and the
0600 file mode enforced when the CLI creates the file.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from lucent.cli.config import (
    DEFAULT_HOST,
    CliConfig,
    config_path,
    ensure_config_file,
    resolve_config,
)
from lucent.cli.errors import ConfigError

PROFILE_CONFIG = """\
default_profile = "default"

[profiles.default]
host = "http://profile-default:1111"
api_key = "hs_profile_default"
default_agent = "profile-agent"

[profiles.work]
host = "http://profile-work:2222"
api_key = "hs_profile_work"
default_agent = "work-agent"
default_model = "profile-model"
default_remote = "profile-remote"
output = "json"
"""

FLAT_CONFIG = """\
host = "http://flat:9999"
api_key = "hs_flat"
default_agent = "flat-agent"
"""


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's real config and environment out of the tests."""
    for var in (
        "LUCENT_CLI_HOST",
        "LUCENT_CLI_API_KEY",
        "LUCENT_CLI_DEFAULT_AGENT",
        "LUCENT_CLI_DEFAULT_MODEL",
        "LUCENT_CLI_DEFAULT_REMOTE",
        "LUCENT_CLI_OUTPUT",
        "LUCENT_CLI_PROFILE",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Built-in defaults
# ---------------------------------------------------------------------------


def test_builtin_defaults_when_nothing_configured(tmp_path: Path) -> None:
    config = resolve_config(config_file=tmp_path / "missing.toml")

    assert config.host == DEFAULT_HOST == "http://127.0.0.1:8766"
    assert config.output == "human"
    assert config.json_output is False
    assert config.api_key is None
    assert config.default_agent is None
    assert config.profile is None
    assert config.config_found is False


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------


def test_config_path_uses_xdg_config_home(tmp_path: Path) -> None:
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
    }

    assert config_path(env) == tmp_path / "xdg" / "lucent" / "config.toml"


def test_config_path_falls_back_to_home(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "home")}

    assert config_path(env) == tmp_path / "home" / ".config" / "lucent" / "config.toml"


def test_config_path_prefers_xdg_over_home(tmp_path: Path) -> None:
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "HOME": str(tmp_path / "home"),
    }

    path = config_path(env)
    assert str(tmp_path / "xdg") in str(path)
    assert str(tmp_path / "home") not in str(path)


# ---------------------------------------------------------------------------
# Precedence: flags > environment > profile > default
# ---------------------------------------------------------------------------


def test_profile_beats_builtin_default(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)

    config = resolve_config(config_file=path)

    assert config.host == "http://profile-default:1111"
    assert config.profile == "default"
    assert config.default_agent == "profile-agent"
    assert config.config_found is True


def test_default_profile_table_is_selected_without_default_profile_key(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "config.toml",
        '[profiles.default]\nhost = "http://implicit-default:1234"\n',
    )

    config = resolve_config(config_file=path)

    assert config.profile == "default"
    assert config.host == "http://implicit-default:1234"


def test_environment_beats_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)
    monkeypatch.setenv("LUCENT_CLI_HOST", "http://env:3333")

    config = resolve_config(config_file=path)

    assert config.host == "http://env:3333"
    # The profile still supplies fields the environment does not override.
    assert config.default_agent == "profile-agent"


def test_flag_beats_environment_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)
    monkeypatch.setenv("LUCENT_CLI_HOST", "http://env:3333")

    config = resolve_config(host="http://flag:4444", config_file=path)

    assert config.host == "http://flag:4444"


def test_environment_variables_cover_every_field(tmp_path: Path) -> None:
    env = {
        "HOME": str(tmp_path / "home"),
        "LUCENT_CLI_HOST": "http://env:5555",
        "LUCENT_CLI_API_KEY": "hs_env_key",
        "LUCENT_CLI_DEFAULT_AGENT": "env-agent",
        "LUCENT_CLI_DEFAULT_MODEL": "env-model",
        "LUCENT_CLI_DEFAULT_REMOTE": "env-remote",
        "LUCENT_CLI_OUTPUT": "json",
    }

    config = resolve_config(env=env, config_file=tmp_path / "missing.toml")

    assert config.host == "http://env:5555"
    assert config.api_key == "hs_env_key"
    assert config.default_agent == "env-agent"
    assert config.default_model == "env-model"
    assert config.default_remote == "env-remote"
    assert config.output == "json"
    assert config.json_output is True


# ---------------------------------------------------------------------------
# Named profiles
# ---------------------------------------------------------------------------


def test_named_profile_selected_by_flag(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)

    config = resolve_config(profile="work", config_file=path)

    assert config.profile == "work"
    assert config.host == "http://profile-work:2222"
    assert config.default_model == "profile-model"
    assert config.default_remote == "profile-remote"
    assert config.output == "json"


def test_named_profile_selected_by_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)
    monkeypatch.setenv("LUCENT_CLI_PROFILE", "work")

    config = resolve_config(config_file=path)

    assert config.profile == "work"
    assert config.host == "http://profile-work:2222"


def test_flag_profile_beats_environment_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)
    monkeypatch.setenv("LUCENT_CLI_PROFILE", "default")

    config = resolve_config(profile="work", config_file=path)

    assert config.profile == "work"
    assert config.host == "http://profile-work:2222"


def test_unknown_profile_is_a_config_error(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)

    with pytest.raises(ConfigError, match="nope"):
        resolve_config(profile="nope", config_file=path)


def test_flat_config_without_profiles(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", FLAT_CONFIG)

    config = resolve_config(config_file=path)

    assert config.profile is None
    assert config.host == "http://flat:9999"
    assert config.api_key == "hs_flat"
    assert config.default_agent == "flat-agent"


# ---------------------------------------------------------------------------
# Output mode
# ---------------------------------------------------------------------------


def test_json_flag_forces_output_mode(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)

    config = resolve_config(json_output=True, config_file=path)

    assert config.output == "json"
    assert config.json_output is True


def test_invalid_output_mode_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LUCENT_CLI_OUTPUT", "yaml")

    with pytest.raises(ConfigError, match="yaml"):
        resolve_config(config_file=tmp_path / "missing.toml")


# ---------------------------------------------------------------------------
# Invalid input
# ---------------------------------------------------------------------------


def test_invalid_toml_is_a_config_error(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", "host = [oops\n")

    with pytest.raises(ConfigError, match="Invalid TOML"):
        resolve_config(config_file=path)


def test_invalid_host_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LUCENT_CLI_HOST", "localhost:8766")

    with pytest.raises(ConfigError, match="Invalid host"):
        resolve_config(config_file=tmp_path / "missing.toml")


# ---------------------------------------------------------------------------
# Credential redaction
# ---------------------------------------------------------------------------


def test_api_key_never_appears_in_repr_or_public_output(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.toml", PROFILE_CONFIG)

    config = resolve_config(config_file=path)

    assert config.api_key == "hs_profile_default"
    assert "hs_profile_default" not in repr(config)
    public = config.public_dict()
    assert "api_key" not in public
    assert public["api_key_configured"] is True
    assert "hs_profile_default" not in repr(public)


# ---------------------------------------------------------------------------
# File creation and permissions
# ---------------------------------------------------------------------------


def test_ensure_config_file_creates_0600_file_and_parent(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "lucent" / "config.toml"

    returned = ensure_config_file(path)

    assert returned == path
    assert path.is_file()
    assert path.parent.is_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "profiles" in path.read_text(encoding="utf-8")


def test_ensure_config_file_tightens_existing_permissions(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('host = "http://keep-me:1"\n', encoding="utf-8")
    path.chmod(0o644)

    ensure_config_file(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Existing content is preserved, not overwritten by the template.
    assert path.read_text(encoding="utf-8") == 'host = "http://keep-me:1"\n'


def test_ensure_config_file_uses_xdg_path(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    env = {"XDG_CONFIG_HOME": str(xdg), "HOME": str(tmp_path / "home")}

    path = ensure_config_file(env=env)

    assert path == xdg / "lucent" / "config.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_ensure_config_file_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.toml"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(target)

    with pytest.raises(ConfigError, match="symlink"):
        ensure_config_file(link)


def test_resolved_config_accepts_cliconfig_instances() -> None:
    # A small guard that the dataclass defaults stay in sync with the module
    # constants command modules will read.
    config = CliConfig()

    assert config.host == DEFAULT_HOST
    assert config.output == "human"
