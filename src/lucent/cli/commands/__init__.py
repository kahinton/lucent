"""Command modules for ``lucent-cli`` and their discovery.

A command module follows one convention:

``add_parser(subparsers) -> argparse.ArgumentParser``
    Attach the command group (and any nested actions) to *subparsers*.
``run(args, config) -> int``
    Execute the parsed namespace and return an exit code.

Discovery imports the modules in this package on demand and reports what each
one exposes. It is deliberately fail-soft: a module that raises on import must
never be able to break the CLI (or the server image that ships the same
console scripts). The entrypoint turns an import failure into a stub that
reports the error and exits 3.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

CommandParserFactory = Callable[[Any], Any]
CommandRunner = Callable[[Any, Any], "int | None"]


@dataclass(frozen=True)
class CommandModule:
    """One module discovered in the command package.

    ``error`` is set when importing the module raised. ``add_parser`` and
    ``run`` are set only when the module actually exposes both callables.
    """

    name: str
    module: str
    add_parser: CommandParserFactory | None = None
    run: CommandRunner | None = None
    error: str | None = None

    @property
    def conforms(self) -> bool:
        """Whether the module exposes the full command convention."""
        return self.add_parser is not None and self.run is not None


def iter_command_modules() -> Iterator[tuple[str, str]]:
    """Yield ``(name, dotted_path)`` for every command module, deterministically.

    Sorted by module name so two builds of the parser see the same order.
    Private modules (leading underscore) are not commands.
    """
    found = [
        (info.name, f"{__name__}.{info.name}")
        for info in pkgutil.iter_modules(__path__)
        if not info.name.startswith("_")
    ]
    for name, dotted in sorted(found):
        yield name, dotted


def discover_commands() -> list[CommandModule]:
    """Import every command module and report what it exposes.

    An import that raises is captured as :attr:`CommandModule.error` rather
    than propagated; one broken command must not take down the rest of the
    surface, and must not be able to break an import of ``lucent.cli.main``.
    """
    discovered: list[CommandModule] = []
    for name, dotted in iter_command_modules():
        try:
            module = importlib.import_module(dotted)
        except Exception as exc:  # noqa: BLE001 - fail-soft is the contract
            discovered.append(
                CommandModule(
                    name=name,
                    module=dotted,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue

        add_parser = getattr(module, "add_parser", None)
        run = getattr(module, "run", None)
        discovered.append(
            CommandModule(
                name=name,
                module=dotted,
                add_parser=add_parser if callable(add_parser) else None,
                run=run if callable(run) else None,
            )
        )
    return discovered


__all__ = ["CommandModule", "discover_commands", "iter_command_modules"]
