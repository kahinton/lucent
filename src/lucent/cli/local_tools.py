"""Tools the CLI runs on the user's own machine, never on the server.

A chat turn executes inside ``lucent-server``. A tool that reads a path on the
person's laptop cannot run there at all — the container cannot see that
filesystem — so the server relays the call to this client
(``tool_execution_request``) and waits for a result posted back to
``POST /api/chat/interactions/{id}/tool-result``.

That makes this module the security boundary. The server records the model's
arguments verbatim and relays the answer verbatim; it deliberately performs no
path validation, because validating against the *container's* paths would
constrain nothing about the machine the bytes are read from. Confinement
belongs here, where the filesystem actually is:

* the user grants one root (``--local-root``);
* every request is resolved — both sides — before comparison, so symlinks are
  followed *before* the confinement check;
* the resolved target must be the root or a descendant of it, compared with
  :func:`os.path.commonpath` so a sibling such as ``/tmp/root-evil`` cannot
  pass a prefix test against ``/tmp/root``.

The only tool in the bridge is :func:`local_list_directory`, a read-only
listing. Nothing here ever raises into the REPL: a refusal or an I/O failure
becomes an ``ERROR: ...`` string, which the client posts so the model is told
what happened instead of the turn dead-ending.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Most entries one listing may return. The overflow is summarized on the last
#: line rather than dropped silently, and 200 keeps a listing comfortably under
#: the server's 64 KiB result cap.
MAX_LISTING_ENTRIES = 200

#: Prefix that marks a client-side refusal/failure for the server and model.
ERROR_PREFIX = "ERROR: "


class LocalToolError(Exception):
    """A local tool request that cannot be completed safely."""


def resolve_under_root(root: str, requested: str) -> Path:
    """Resolve *requested* inside *root*, refusing every escape.

    Both the root and the candidate are resolved with ``strict=True`` first, so
    a symlink is compared by the path it points at, not by where it sits.
    Absolute escapes, ``..`` traversal that ends outside, and symlinks whose
    target is outside are all the same failure here: the resolved candidate's
    :func:`os.path.commonpath` with the resolved root is not the root itself.

    Raises :class:`LocalToolError` (never returns a path outside the root).
    """
    if root is None or not str(root).strip():
        raise LocalToolError("no local root is granted")

    root_path = Path(str(root)).expanduser()
    try:
        if not root_path.is_dir():
            raise LocalToolError(
                f"local root {str(root)!r} does not exist or is not a directory"
            )
        root_resolved = root_path.resolve(strict=True)
    except LocalToolError:
        raise
    except OSError as exc:
        raise LocalToolError(f"local root {str(root)!r} is not accessible: {exc}") from exc

    text = str(requested).strip() if requested is not None else ""
    if not text:
        text = "."
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    try:
        candidate_resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise LocalToolError(f"path {text!r} cannot be resolved: {exc}") from exc

    try:
        common = os.path.commonpath([str(root_resolved), str(candidate_resolved)])
    except ValueError as exc:
        # Different drives/volumes: commonpath cannot express a containment
        # relationship, so it is not one.
        raise LocalToolError(f"path {text!r} is outside the allowed root") from exc

    if common != str(root_resolved):
        raise LocalToolError(
            f"path {text!r} escapes the allowed root {root_resolved}"
        )
    return candidate_resolved


def format_listing(entries: list[Path]) -> str:
    """Render sorted directory *entries* as the bridge's listing text.

    Directories carry a trailing ``/``; the list is capped at
    :data:`MAX_LISTING_ENTRIES` with an explicit ``... (N more)`` last line so
    the model knows the result was truncated rather than complete.
    """
    ordered = sorted(entries, key=lambda entry: entry.name)
    shown = ordered[:MAX_LISTING_ENTRIES]
    lines = [
        entry.name + ("/" if entry.is_dir() else "")
        for entry in shown
    ]
    remaining = len(ordered) - len(shown)
    if remaining > 0:
        lines.append(f"... ({remaining} more)")
    if not lines:
        return "(empty directory)"
    return "\n".join(lines)


def local_list_directory(path: str, root: str) -> str:
    """List one directory on the user's machine, confined to *root*.

    Returns the listing on success, or a string beginning with
    :data:`ERROR_PREFIX` when the root is missing, the path escapes it, or the
    directory cannot be read. It never raises: the REPL posts whatever this
    returns and keeps the turn alive.
    """
    try:
        directory = resolve_under_root(root, path)
        if not directory.is_dir():
            raise LocalToolError(f"path {str(path)!r} is not a directory")
        return format_listing(list(directory.iterdir()))
    except LocalToolError as exc:
        return f"{ERROR_PREFIX}{exc}"
    except OSError as exc:
        return f"{ERROR_PREFIX}could not read {str(path)!r}: {exc}"
    except Exception as exc:  # noqa: BLE001 — never raise into the REPL
        return f"{ERROR_PREFIX}local tool failed: {exc}"


__all__ = [
    "ERROR_PREFIX",
    "LocalToolError",
    "MAX_LISTING_ENTRIES",
    "format_listing",
    "local_list_directory",
    "resolve_under_root",
]
