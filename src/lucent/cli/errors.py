"""Exception hierarchy for ``lucent-cli``.

Commands raise :class:`CliError` subclasses; :func:`lucent.cli.main.run` turns
them into a human message on stderr or a ``--json`` error envelope, and returns
``exit_code``. Keeping the classification on the exception means the entrypoint
never needs a command-specific error table.
"""

from __future__ import annotations

from typing import ClassVar


class CliError(Exception):
    """Base class for expected, user-facing CLI failures."""

    exit_code: ClassVar[int] = 1
    code: ClassVar[str] = "error"

    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code
        if code is not None:
            self.code = code


class ConfigError(CliError):
    """The config file, environment, or flags cannot be resolved."""

    exit_code = 1
    code = "config_error"
