"""Packaging contract for the remote agent on a machine with no checkout.

``lucent-cli remote bootstrap`` is only tied into the CLI if the agent script
travels with the wheel. These tests pin the two artifacts that guarantee it:

* the built wheel contains ``lucent/_shipped/lucent_remote_agent.py`` (and its
  shell wrapper), and declares the ``lucent-remote-agent`` console script;
* the launcher that console script points at imports no server/API/CLI
  modules, so shipping it into the server image stays inert.

The wheel test needs the ``build`` package; environments without it skip with a
named reason rather than failing (the build is exercised in CI/dev shells that
install the dev extra).
"""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
AGENT_IN_WHEEL = "lucent/_shipped/lucent_remote_agent.py"
WRAPPER_IN_WHEEL = "lucent/_shipped/start_remote_agent.sh"


def _build_module_available() -> bool:
    completed = subprocess.run(
        [sys.executable, "-c", "import build"],
        capture_output=True,
    )
    return completed.returncode == 0


def test_wheel_ships_the_remote_agent_and_its_console_script(
    tmp_path: Path,
) -> None:
    if not _build_module_available():
        pytest.skip("the `build` package is not installed, so a wheel cannot be built here")

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--outdir",
            str(tmp_path),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]

    wheels = sorted(tmp_path.glob("lucent-*.whl"))
    assert len(wheels) == 1, [path.name for path in wheels]

    with zipfile.ZipFile(wheels[0]) as wheel:
        names = set(wheel.namelist())
        entry_points_name = next(
            name for name in names if name.endswith(".dist-info/entry_points.txt")
        )
        entry_points = configparser.ConfigParser()
        entry_points.read_string(wheel.read(entry_points_name).decode("utf-8"))

    assert AGENT_IN_WHEEL in names
    assert WRAPPER_IN_WHEEL in names
    assert (
        entry_points["console_scripts"]["lucent-remote-agent"]
        == "lucent.remote_agent_launcher:main"
    )


def test_launcher_import_does_not_pull_in_server_api_or_cli(
    tmp_path: Path,
) -> None:
    code = (
        "import sys\n"
        "import lucent.remote_agent_launcher\n"
        "blocked = [\n"
        "    name for name in ('lucent.server', 'lucent.api.app', 'lucent.cli')\n"
        "    if name in sys.modules\n"
        "]\n"
        "print(blocked)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,  # outside the repo: only PYTHONPATH can find lucent
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    assert completed.stdout.strip() == "[]"


def test_launcher_dispatches_into_the_agent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lucent.remote_agent_launcher import main

    # The launcher resolves the checkout copy when run from the source tree, so
    # this exercises the load + dataclass registration path the console script
    # uses. ``--help`` makes the agent's own parser exit before any network.
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])

    assert excinfo.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_launcher_resolves_the_shipped_copy_then_a_checkout(tmp_path: Path) -> None:
    from lucent.remote_agent_launcher import _resolve_agent_path

    package_dir = tmp_path / "site-packages" / "lucent"
    shipped = package_dir / "_shipped" / "lucent_remote_agent.py"
    shipped.parent.mkdir(parents=True)
    shipped.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    assert _resolve_agent_path(package_dir) == shipped

    # Editable layout: the package lives at <root>/src/lucent and the script is
    # still at <root>/scripts/lucent_remote_agent.py.
    root = tmp_path / "checkout"
    editable = root / "src" / "lucent"
    editable.mkdir(parents=True)
    checkout_agent = root / "scripts" / "lucent_remote_agent.py"
    checkout_agent.parent.mkdir()
    checkout_agent.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    assert _resolve_agent_path(editable) == checkout_agent
