"""Console-script launcher for the shipped remote agent.

``lucent-remote-agent`` is a thin entry point over the stdlib-only agent script
that the wheel ships at ``lucent/_shipped/lucent_remote_agent.py`` (see the
``force-include`` block in ``pyproject.toml``). The agent is deliberately not a
package module: it must stay a single file that can be copied onto a host with
no Lucent installed. This launcher only loads that file and calls its
``main(argv)``.

Import graph discipline: this module imports stdlib plus the agent file and
nothing else. It must never import ``lucent.server``, ``lucent.api``, or
``lucent.cli`` — Dockerfile's ``COPY /usr/local/bin/lucent*`` puts this entry
point into the server image too, where importing the server stack from a
console script would be both slow and circular.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _resolve_agent_path(package_dir: Path | None = None) -> Path:
    """The shipped agent script, or the checkout copy for an editable install.

    ``package_dir`` is the directory containing this module (the installed
    ``lucent`` package). It is a parameter so tests can point at a simulated
    distribution layout without touching the real package.
    """
    package_dir = Path(__file__).resolve().parent if package_dir is None else package_dir
    candidates = [package_dir / "_shipped" / "lucent_remote_agent.py"]
    # Editable installs run from the source tree, where the script still lives
    # at ``<repo>/scripts/``. Only reached when no shipped copy exists.
    candidates.extend(
        parent / "scripts" / "lucent_remote_agent.py"
        for parent in [package_dir, *package_dir.parents][:5]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    searched = "\n  ".join(str(candidate) for candidate in candidates)
    raise FileNotFoundError(
        "Cannot find lucent_remote_agent.py. Reinstall Lucent, or set the agent "
        "path explicitly for `lucent-cli remote bootstrap`.\nSearched:\n  "
        + searched
    )


def _load_agent(path: Path):
    spec = importlib.util.spec_from_file_location("_lucent_remote_agent", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"Cannot load the remote agent from {path}")
    module = importlib.util.module_from_spec(spec)
    # ``dataclasses`` resolves string annotations through ``sys.modules``, and
    # the agent is a dataclass module: it must be registered before execution.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def main(argv: list[str] | None = None) -> int:
    try:
        path = _resolve_agent_path()
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    agent = _load_agent(path)
    return agent.main(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":  # pragma: no cover - console-script fallback
    sys.exit(main())
