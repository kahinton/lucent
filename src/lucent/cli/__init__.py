"""Lucent's first-party terminal client (``lucent-cli``).

The import surface is deliberately small: nothing in this package may import
the server, database, or MCP layers at module import time. The CLI is a *client*
of a running Lucent instance over HTTP, so it has to start on machines that
have no database driver or service configuration.

The helpers below are the single place command modules emit machine-readable
results. A command module must not grow its own JSON formatting: build the
payload with :func:`json_envelope` and write it with :func:`emit_json`, so
``--json`` keeps one stable schema across the whole command tree.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import Any, TextIO

__all__ = ["emit_json", "json_envelope"]


def json_envelope(
    *,
    command: str,
    ok: bool,
    data: Any = None,
    error: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the stable ``--json`` payload shared by every command.

    Success payloads carry ``data``; failures carry ``error`` with ``code`` and
    ``message``. Exactly one of the two is present, so a consumer never has to
    guess which shape it received.
    """
    envelope: dict[str, Any] = {"command": command, "ok": ok}
    if ok:
        envelope["data"] = {} if data is None else data
    else:
        envelope["error"] = (
            dict(error) if error else {"code": "error", "message": "Unknown error"}
        )
    return envelope


def emit_json(payload: Mapping[str, Any], *, stream: TextIO | None = None) -> None:
    """Write one JSON document plus a newline to *stream* (stdout by default)."""
    target = sys.stdout if stream is None else stream
    json.dump(payload, target, ensure_ascii=False, sort_keys=True)
    target.write("\n")
    target.flush()
