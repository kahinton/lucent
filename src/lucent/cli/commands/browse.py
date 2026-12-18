"""``lucent-cli browse`` — open the full-screen terminal container.

``browse`` draws a tabbed viewer over an alternate screen, so it does not
belong on a pipe and does not belong in ``--json`` output: both are refused
with a named reason and exit code 2 before the renderer is touched. The
container itself lives in :mod:`lucent.cli.browse`; this module is only the
command-surface adapter (``add_parser`` + ``run``), matching every other
command group.
"""

from __future__ import annotations

import argparse
from typing import Any

from lucent.cli import emit_json, json_envelope
from lucent.cli.config import CliConfig

COMMAND_NAME = "browse"

#: Same code argparse uses for usage errors: the request cannot be honoured
#: in this process, so another interactive invocation is required.
EXIT_USAGE = 2


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``browse`` command to *subparsers*."""
    return subparsers.add_parser(
        COMMAND_NAME,
        help="Open the full-screen browse container",
        description=(
            "Open the full-screen browse container. It needs an interactive "
            "terminal on both stdin and stdout, so it refuses a pipe and "
            "--json."
        ),
    )


def run(args: argparse.Namespace, config: CliConfig) -> int:
    """Dispatch ``lucent-cli browse`` (registered as ``COMMANDS['browse']``)."""
    if config.json_output:
        emit_json(
            json_envelope(
                command=COMMAND_NAME,
                ok=False,
                error={
                    "code": "not_a_terminal",
                    "message": (
                        "browse draws a full-screen terminal UI and cannot render under --json."
                    ),
                },
            )
        )
        return EXIT_USAGE
    # Imported here so building `--help` (which imports every command module)
    # never pulls in prompt_toolkit or the container.
    from lucent.cli.browse import run_browse

    # The resolved config carries --host / --profile; without it every pane
    # would resolve its own and the container could show another server.
    return run_browse(config=config)


__all__ = ["COMMAND_NAME", "EXIT_USAGE", "add_parser", "run"]
