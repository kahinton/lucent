"""Script task kind: config validation, network checks, and output parsing.

A ``script`` task executes a program directly inside an approved sandbox
template — no agent session, no chat model, no engine. This module owns the
parts shared by authoring (config shape, template/network checks) and dispatch
(interpreter derivation, stdout parsing, output-contract validation), so a
script authored through any surface is held to the same rules.

Config shape (``execution_config``)::

    {
      "source": "inline" | "git",          # required
      "script": "<body>",                  # required for inline
      "interpreter": "python3",            # optional; shebang wins, else python3
      "repo_url": "https://...", "ref": "...", "path": "bin/run",  # for git
      "credential": "secret://git.token",  # optional; a reference, never a token
      "stdin": "...",                      # optional payload on stdin
      "env": {"NAME": "secret://..."},     # optional process environment
      "tool_access": {                     # optional; absent = no Lucent tools
        "tools": ["search_memories"],
        "allow_writes": False,
      },
    }

``tool_access`` declares the Lucent MCP tools a script may call. Dispatch
mints a short-lived, user-scoped key for a task that declares it and injects
the key into the script's process environment at exec time; the declaration is
validated here so an unknown tool fails at authoring instead of silently doing
nothing at run time. Absence of the key means the script has no Lucent tool
access, which is the existing behaviour.

Trigger-payload delivery (implicit input, no config key). When the task's
request was created by an external trigger, the payload persisted on the
request row is delivered to the script — but only when the author did not
author ``stdin``; an authored ``stdin`` always wins. The payload envelope
(``{kind, content_type, byte_size, payload}``) arrives on stdin as JSON, so a
script can ``json.load(sys.stdin)``. The raw payload value is also written to
a file inside the sandbox, whose path is exported as
``LUCENT_TRIGGER_PAYLOAD_FILE`` (see :data:`SCRIPT_PAYLOAD_FILE_ENV`). Delivery
is capped at :data:`SCRIPT_PAYLOAD_MAX_BYTES`; an oversized payload fails the
task before the sandbox is provisioned and before any byte reaches the script.

A git source is resolved at dispatch: the executor shallow-fetches ``ref``
(commit SHA, branch, or tag) into a task-scoped directory under the sandbox
working dir and runs ``path`` from the checkout. Only ``https://`` URLs are
accepted — ssh/scp-style transports are rejected at authoring time. Tokens are
never stored in the config: ``credential`` (and any sensitive ``env`` value)
must be a ``secret://`` or ``credential://`` reference resolved by the secrets
service at dispatch.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse

from jsonschema import ValidationError, validate

SCRIPT_KIND = "script"
SCRIPT_SOURCES = ("inline", "git")
SCRIPT_DEFAULT_INTERPRETER = "python3"

# A ref that looks like a commit SHA. Git resolves short SHAs; classification
# only decides whether the result must be reported as "not pinned".
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

# The credential helper written into the sandbox for git-sourced clones. It
# reads the token from the exec environment (never from the script, the
# command line, the repository URL, or on-disk config), so the token exists
# only in the lifetime of the clone process.
GIT_ASKPASS_SCRIPT = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    '  *Username*) printf "%s\\n" "${LUCENT_GIT_USERNAME:-x-access-token}" ;;\n'
    '  *Password*) printf "%s\\n" "${LUCENT_GIT_TOKEN:-}" ;;\n'
    '  *) printf "\\n" ;;\n'
    "esac\n"
)

# Explicit transport caps. stdout/stderr are bounded when they leave the
# sandbox, and failure diagnostics carry a bounded preview — a runaway script
# must not be able to fill the task row or the event log.
SCRIPT_STDOUT_CAP = 50_000
SCRIPT_STDERR_CAP = 20_000
SCRIPT_PREVIEW_CHARS = 2_000

# Implicit trigger-payload input. The env var names the file holding the raw
# payload inside the sandbox; it is set only when a payload is actually
# delivered, so a script can test for it to know whether input exists.
SCRIPT_PAYLOAD_FILE_ENV = "LUCENT_TRIGGER_PAYLOAD_FILE"

# Delivery cap for a persisted trigger payload, measured on the encoded
# envelope written to stdin. The webhook receiver already caps a raw body at
# 256 KiB (MAX_WORKFLOW_WEBHOOK_BODY_BYTES); 512 KiB leaves room for the
# envelope's descriptor fields and re-serialisation while still refusing a
# payload far larger than any accepted delivery.
SCRIPT_PAYLOAD_MAX_BYTES = 512 * 1024

SCRIPT_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Script execution config. When the request carries a persisted trigger "
        "payload and this config authors no 'stdin', the payload envelope is "
        "delivered on stdin as JSON and the raw payload is written to a file "
        f"named by the {SCRIPT_PAYLOAD_FILE_ENV} environment variable "
        f"(at most {SCRIPT_PAYLOAD_MAX_BYTES} bytes; larger fails the task)."
    ),
    "required": ["source"],
    "additionalProperties": False,
    "properties": {
        "source": {"enum": list(SCRIPT_SOURCES)},
        "script": {"type": "string", "description": "Program body for inline source"},
        "interpreter": {
            "type": "string",
            "description": "Command to run the script with; derived from the shebang when omitted",
        },
        "repo_url": {"type": "string"},
        "ref": {"type": "string"},
        "path": {"type": "string"},
        "credential": {
            "type": "string",
            "description": (
                "secret:// or credential:// reference for a private repository; "
                "a literal token is rejected"
            ),
        },
        "stdin": {"type": "string"},
        "env": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
        "tool_access": {
            "type": "object",
            "description": (
                "Lucent MCP tools this script may call. When present, dispatch "
                "mints a short-lived key scoped to the declaring user and "
                "injects it into the script's environment. Absent means no "
                "Lucent tool access."
            ),
            "additionalProperties": False,
            "required": ["tools"],
            "properties": {
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 64,
                    "uniqueItems": True,
                },
                "allow_writes": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether the declaration may include write tools",
                },
            },
        },
    },
}

_KNOWN_CONFIG_KEYS = frozenset(SCRIPT_CONFIG_SCHEMA["properties"])

# The declaration is deliberately small and closed: a tool name list and one
# boolean. Anything else is rejected so the persisted declaration stays
# auditable and a later field cannot be smuggled in through JSONB.
_TOOL_ACCESS_KEYS = frozenset({"tools", "allow_writes"})
SCRIPT_TOOL_ACCESS_MAX_TOOLS = 64


class ScriptConfigError(ValueError):
    """Raised when a script task's execution_config is malformed."""


@lru_cache(maxsize=1)
def _registered_mcp_tool_names() -> frozenset[str]:
    """The names of every tool currently registered on Lucent's MCP server.

    The server app is the authoritative registry (a name that is not on it
    cannot be called), and it is imported lazily so authoring a script without
    ``tool_access`` never pays for building the catalog. Cached after the
    first declared script is validated.
    """
    from lucent.server import mcp

    return frozenset(mcp._tool_manager._tools)


def validate_tool_access(value: Any) -> None:
    """Validate an ``execution_config.tool_access`` declaration.

    Strict by design: the declaration is persisted, returned on every task
    read, and later enforced server-side. A typo in a tool name must fail at
    authoring rather than silently grant nothing (or, worse, be accepted by a
    future loose check). Names are compared in canonical form so a namespaced
    alias cannot declare the same tool twice, and a name that is not currently
    registered on the MCP server is rejected.
    """
    if not isinstance(value, dict):
        raise ScriptConfigError(
            "execution_config.tool_access must be an object with 'tools' and "
            "an optional 'allow_writes' boolean"
        )

    unknown = set(value) - _TOOL_ACCESS_KEYS
    if unknown:
        raise ScriptConfigError(
            f"execution_config.tool_access has unsupported keys {sorted(unknown)}; "
            f"allowed: {sorted(_TOOL_ACCESS_KEYS)}"
        )

    tools = value.get("tools")
    if not isinstance(tools, list) or not tools:
        raise ScriptConfigError(
            "execution_config.tool_access.tools must be a non-empty array of "
            "Lucent MCP tool names"
        )
    if len(tools) > SCRIPT_TOOL_ACCESS_MAX_TOOLS:
        raise ScriptConfigError(
            f"execution_config.tool_access.tools accepts at most "
            f"{SCRIPT_TOOL_ACCESS_MAX_TOOLS} names (got {len(tools)})"
        )

    from lucent.llm.tool_approval import canonical_tool_name

    canonical: list[str] = []
    for raw in tools:
        if not isinstance(raw, str) or not raw.strip():
            raise ScriptConfigError(
                "execution_config.tool_access.tools must contain non-empty "
                "strings"
            )
        name = canonical_tool_name(raw)
        if not name:
            raise ScriptConfigError(
                f"execution_config.tool_access.tools contains an unusable tool "
                f"name {raw!r}"
            )
        canonical.append(name)

    duplicates = sorted({name for name in canonical if canonical.count(name) > 1})
    if duplicates:
        raise ScriptConfigError(
            f"execution_config.tool_access.tools names {duplicates} more than "
            "once after canonicalization; each tool may be declared only once"
        )

    try:
        registered = _registered_mcp_tool_names()
    except Exception as exc:  # noqa: BLE001 — fail closed on a broken catalog
        raise ScriptConfigError(
            "could not load the MCP tool catalog to validate "
            f"execution_config.tool_access: {exc}"
        ) from exc
    unknown_tools = sorted({name for name in canonical if name not in registered})
    if unknown_tools:
        raise ScriptConfigError(
            f"execution_config.tool_access.tools contains unknown Lucent tool "
            f"name(s) {unknown_tools}; use list_task_kinds() or the MCP tool "
            "catalog for valid names"
        )

    allow_writes = value.get("allow_writes", False)
    if not isinstance(allow_writes, bool):
        raise ScriptConfigError(
            "execution_config.tool_access.allow_writes must be a boolean"
        )


def summarize_tool_access(value: Any) -> dict[str, Any]:
    """Project a persisted ``tool_access`` declaration for display.

    Returns only what a reviewer needs to judge reach *before* a run: whether
    access was declared at all, the declared tool names in author order, and
    the ``allow_writes`` flag (default ``False``). A declaration that is absent
    or malformed reads as "not declared", because enforcement treats it the
    same way (deny-by-default) — the display must never invent access the
    runtime would refuse.

    The projection never contains key material. The declaration stores none:
    dispatch mints a short-lived key and injects it into the exec environment
    only, so there is nothing here to leak into HTML or a client bundle.
    """
    if not isinstance(value, dict):
        return {"declared": False, "tools": [], "allow_writes": False}
    tools = value.get("tools")
    if not isinstance(tools, list):
        return {"declared": False, "tools": [], "allow_writes": False}
    names = [item for item in tools if isinstance(item, str) and item.strip()]
    if not names:
        return {"declared": False, "tools": [], "allow_writes": False}
    return {
        "declared": True,
        "tools": names,
        # Fail closed: anything other than a literal ``True`` reads as "not
        # allowed", matching the schema default.
        "allow_writes": value.get("allow_writes") is True,
    }


def validate_repo_url(repo_url: str) -> str:
    """Require an HTTPS repository URL and return it unchanged.

    Sandboxed clones are HTTPS-only: ssh/scp-style transports need host keys
    and an agent socket the sandbox does not have, and plain http would put a
    credential on the wire. Credentials must come from a reference, so a URL
    carrying userinfo is rejected before it can be persisted.
    """
    url = str(repo_url or "").strip()
    if not url:
        raise ScriptConfigError("A git-sourced script task requires 'repo_url'")
    if any(char in url for char in ("\n", "\r", "\t", " ")):
        raise ScriptConfigError(
            "execution_config.repo_url must not contain whitespace or control characters"
        )
    if "://" not in url:
        raise ScriptConfigError(
            "execution_config.repo_url must be an https:// URL — ssh/scp-style "
            f"URLs are not supported in sandboxed clones (got {url!r}); use "
            "https://host/owner/repo.git"
        )

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise ScriptConfigError(
            "execution_config.repo_url must use https:// — "
            f"{scheme or 'unknown'!r} URLs are not supported in sandboxed "
            "clones; use https://host/owner/repo.git"
        )
    if not parsed.hostname:
        raise ScriptConfigError(
            "execution_config.repo_url must name a host (https://host/owner/repo.git)"
        )
    if parsed.username or parsed.password:
        raise ScriptConfigError(
            "execution_config.repo_url must not embed credentials — set "
            "execution_config.credential to a secret:// or credential:// "
            "reference instead"
        )
    return url


def validate_git_ref(ref: str) -> str:
    """Require a non-empty ref that cannot be mistaken for a git option."""
    value = str(ref or "").strip()
    if not value:
        raise ScriptConfigError("A git-sourced script task requires 'ref'")
    if value.startswith("-"):
        raise ScriptConfigError(
            f"execution_config.ref must not start with '-' (got {value!r})"
        )
    if any(char in value for char in ("\n", "\r", "\t", " ")):
        raise ScriptConfigError(
            "execution_config.ref must not contain whitespace or control characters"
        )
    return value


def normalize_repo_path(path: str) -> str:
    """Return a repository-relative path that cannot escape the checkout."""
    value = str(path or "").strip()
    if not value:
        raise ScriptConfigError("A git-sourced script task requires 'path'")
    if value.startswith(("/", "~")) or "\\" in value or "\x00" in value:
        raise ScriptConfigError(
            f"execution_config.path must be relative to the repository root "
            f"(got {value!r})"
        )
    normalized = posixpath.normpath(value)
    if normalized in (".", "..") or normalized.startswith("../"):
        raise ScriptConfigError(
            f"execution_config.path must name a file inside the repository "
            f"(got {value!r})"
        )
    return normalized


def validate_credential_reference(value: str) -> str:
    """Require a secrets-service reference, never a literal token."""
    from lucent.secrets.utils import is_credential_reference, is_secret_reference

    text = str(value or "").strip()
    if not (is_secret_reference(text) or is_credential_reference(text)):
        raise ScriptConfigError(
            "execution_config.credential must be a secret:// or credential:// "
            "reference resolved by the secrets service — a literal token must "
            "never be stored in execution_config"
        )
    return text


def is_commit_sha(ref: str) -> bool:
    """Whether ``ref`` is shaped like a commit SHA rather than a branch/tag."""
    return bool(_COMMIT_SHA_RE.match(str(ref or "").strip().lower()))


def ref_pinning(ref: str, resolved_sha: str | None) -> dict[str, Any]:
    """Describe whether the configured ref resolved to a pinned commit.

    A branch or tag resolves to whatever it points at now, so a run is not
    reproducible from the config alone. The result records the actual SHA and
    a warning instead of silently claiming determinism.
    """
    requested = str(ref or "").strip()
    sha = str(resolved_sha or "").strip().lower()
    pinned = bool(sha) and is_commit_sha(requested) and sha.startswith(
        requested.lower()
    )
    if pinned:
        return {
            "ref": requested,
            "ref_kind": "commit",
            "resolved_sha": sha,
            "pinned": True,
            "warning": None,
        }
    if is_commit_sha(requested):
        kind = "commit"
        warning = (
            f"Ref '{requested}' did not resolve to that commit (resolved to "
            f"{sha or 'unknown'}); the run is not pinned to the requested SHA"
        )
    else:
        kind = "branch_or_tag"
        warning = (
            f"Ref '{requested}' is a branch or tag, so it was not pinned to a "
            f"commit SHA (resolved to {sha or 'unknown'}); use a full "
            "40-character commit SHA for reproducible runs"
        )
    return {
        "ref": requested,
        "ref_kind": kind,
        "resolved_sha": sha,
        "pinned": False,
        "warning": warning,
    }


def git_resolution_steps(
    repo_url: str, ref: str, repo_dir: str
) -> list[tuple[str, list[str]]]:
    """Return the shallow, ref-addressed steps that materialize a checkout.

    ``git init`` + ``fetch --depth=1 <ref>`` handles a commit SHA, a branch,
    and a tag uniformly, and keeps history at depth 1. Every step is argv (no
    shell) so a URL or ref can never be re-interpreted as a command.
    """
    return [
        ("init", ["git", "init", "-q", repo_dir]),
        ("remote", ["git", "-C", repo_dir, "remote", "add", "origin", repo_url]),
        ("fetch", ["git", "-C", repo_dir, "fetch", "--depth=1", "origin", ref]),
        (
            "checkout",
            ["git", "-C", repo_dir, "checkout", "-q", "--detach", "FETCH_HEAD"],
        ),
        ("rev_parse", ["git", "-C", repo_dir, "rev-parse", "HEAD"]),
    ]



def validate_script_config(config: dict[str, Any] | None) -> None:
    """Structural validation of a script task's ``execution_config``.

    Registered on the task-kind spec, so every authoring surface reaches this
    through :func:`lucent.task_kinds.validate_task_kind_payload`.
    """
    if not isinstance(config, dict) or not config:
        raise ScriptConfigError(
            "A script task requires execution_config with at least 'source'"
        )

    unknown = set(config) - _KNOWN_CONFIG_KEYS
    if unknown:
        raise ScriptConfigError(
            f"execution_config has unsupported keys {sorted(unknown)}; "
            f"allowed: {sorted(_KNOWN_CONFIG_KEYS)}"
        )

    source = config.get("source")
    if source not in SCRIPT_SOURCES:
        raise ScriptConfigError(
            f"execution_config.source must be one of {list(SCRIPT_SOURCES)}; "
            f"got {source!r}"
        )

    interpreter = config.get("interpreter")
    if interpreter is not None and (
        not isinstance(interpreter, str) or not interpreter.strip()
    ):
        raise ScriptConfigError("execution_config.interpreter must be a non-empty string")

    stdin = config.get("stdin")
    if stdin is not None and not isinstance(stdin, str):
        raise ScriptConfigError("execution_config.stdin must be a string")

    env = config.get("env")
    if env is not None:
        if not isinstance(env, dict):
            raise ScriptConfigError("execution_config.env must be an object")
        for key, value in env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ScriptConfigError(
                    "execution_config.env must map string names to string values"
                )
        # Sensitive names must carry a reference, not a literal value — the
        # config is persisted and returned on every task read.
        from lucent.secrets.utils import validate_env_var_references

        validate_env_var_references(env)

    if "tool_access" in config:
        validate_tool_access(config["tool_access"])

    if source == "inline":
        script = config.get("script")
        if not isinstance(script, str) or not script.strip():
            raise ScriptConfigError(
                "An inline script task requires a non-empty 'script' body"
            )
    else:  # git
        validate_repo_url(str(config.get("repo_url") or ""))
        validate_git_ref(str(config.get("ref") or ""))
        normalize_repo_path(str(config.get("path") or ""))
        credential = config.get("credential")
        if credential is not None:
            validate_credential_reference(str(credential))


def interpreter_from_shebang(line: str | None) -> str | None:
    """Return the interpreter named by a shebang line, if it has one."""
    first_line = (line or "").splitlines()[0].strip() if (line or "").strip() else ""
    if not first_line.startswith("#!"):
        return None
    shebang = first_line[2:].strip()
    try:
        parts = shlex.split(shebang)
    except ValueError:
        parts = shebang.split()
    if len(parts) >= 2 and parts[0].endswith("/env"):
        return parts[1]
    return parts[0] if parts else None


def derive_interpreter(config: dict[str, Any]) -> str:
    """Return the command used to run an inline script.

    An explicit ``interpreter`` wins. Otherwise a shebang line is honoured
    (``#!/usr/bin/env python3`` → ``python3``), and a script with neither
    defaults to ``python3``.
    """
    explicit = config.get("interpreter")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()

    body = config.get("script") or ""
    return interpreter_from_shebang(body) or SCRIPT_DEFAULT_INTERPRETER


def interpreter_argv(interpreter: str) -> list[str]:
    """Split an interpreter command into an argv prefix."""
    return shlex.split(interpreter)


def repo_host(repo_url: str) -> str | None:
    """Extract the host from an http(s)/ssh/git/scp-style repository URL."""
    url = str(repo_url or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.hostname
    if not host and "://" not in url and "@" in url:
        # scp-style: git@github.com:org/repo.git
        host = url.split("@", 1)[1].split(":", 1)[0]
    return host.lower() if host else None


def template_reaches_host(template_config: dict[str, Any] | None, host: str) -> bool:
    """Whether a resolved sandbox template's network policy can reach ``host``.

    An unknown/absent template (``None``) is treated as permissive here — this
    helper only narrows a decision that the template actually expresses.
    """
    if not template_config:
        return True
    mode = str(template_config.get("network_mode") or "").strip().lower()
    if mode in ("", "bridge"):
        return True
    if mode == "none":
        return False
    allowed = template_config.get("allowed_hosts") or []
    host = host.lower()
    for entry in allowed:
        candidate = str(entry).strip().lower()
        if not candidate:
            continue
        if candidate.startswith("*."):
            candidate = candidate[2:]
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


def validate_script_task(
    *,
    config: dict[str, Any] | None,
    sandbox_template_id: str | None,
    sandbox_config: dict[str, Any] | None = None,
    template_config: dict[str, Any] | None = None,
    inline_sandbox_config: bool = False,
) -> None:
    """Validate a script task's whole payload at creation time.

    ``template_config`` is the resolved template (``to_sandbox_config`` output)
    when the caller could resolve one. It is what makes the git-host network
    rejection specific instead of a generic dispatch failure later.
    """
    validate_script_config(config)
    assert config is not None  # validate_script_config guarantees a dict

    if not sandbox_template_id:
        raise ScriptConfigError(
            "A script task requires sandbox_template_id — scripts run only "
            "inside an approved sandbox template"
        )
    if inline_sandbox_config and sandbox_config:
        raise ScriptConfigError(
            "A script task cannot use inline sandbox_config; choose an "
            "approved sandbox template with sandbox_template_id"
        )

    if config.get("source") != "git":
        return

    host = repo_host(str(config.get("repo_url") or ""))
    if not host:
        raise ScriptConfigError(
            "A git-sourced script task requires a repo_url with a resolvable host"
        )
    if template_config is not None and not template_reaches_host(
        template_config, host
    ):
        mode = template_config.get("network_mode")
        allowed = list(template_config.get("allowed_hosts") or [])
        raise ScriptConfigError(
            f"Sandbox template cannot reach git host '{host}' "
            f"(network_mode={mode!r}, allowed_hosts={allowed!r}); add the host "
            "to the template's network allowlist or use an inline script"
        )


def truncate(text: str | None, cap: int) -> tuple[str, bool]:
    """Cap ``text`` and report whether anything was removed."""
    value = "" if text is None else str(text)
    if len(value) <= cap:
        return value, False
    return (
        f"{value[:cap]}\n... [truncated {len(value) - cap} chars]",
        True,
    )


def preview(text: str | None, limit: int = SCRIPT_PREVIEW_CHARS) -> str:
    """A bounded, single-purpose preview for failure diagnostics."""
    return truncate(text, limit)[0]


class TriggerPayloadTooLargeError(ValueError):
    """A persisted trigger payload cannot be delivered within the size cap.

    Fail-closed: the payload is not delivered in part, and the task fails
    before a sandbox is provisioned. The message names the limit and the
    actual size, never the payload itself.
    """


def encode_trigger_payload(payload: dict[str, Any]) -> tuple[bytes, bytes]:
    """Encode a persisted trigger payload for delivery into a sandbox.

    Returns ``(stdin_bytes, file_bytes)``:

    * ``stdin_bytes`` — the whole stored envelope (``kind``, ``content_type``,
      ``byte_size``, ``payload``) as compact UTF-8 JSON. This is uniform for
      JSON and text deliveries, so a script can branch on ``kind``.
    * ``file_bytes`` — the raw payload itself: the decoded text for a text
      delivery, otherwise the re-serialised JSON value.

    The payload is encoded in full before anything is written, so a cap
    violation is raised here and no partial payload ever reaches the script.
    """
    stdin_bytes = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")

    inner = payload.get("payload")
    if payload.get("kind") == "text" and isinstance(inner, str):
        file_bytes = inner.encode("utf-8")
    else:
        file_bytes = json.dumps(
            inner, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

    actual = max(len(stdin_bytes), len(file_bytes))
    if actual > SCRIPT_PAYLOAD_MAX_BYTES:
        raise TriggerPayloadTooLargeError(
            f"Trigger payload is {actual} bytes, which exceeds the "
            f"{SCRIPT_PAYLOAD_MAX_BYTES}-byte trigger payload limit "
            "(SCRIPT_PAYLOAD_MAX_BYTES); nothing was delivered and the step "
            "was not run — reduce the payload sent to the workflow"
        )
    return stdin_bytes, file_bytes


def parse_script_stdout(
    stdout: str | None,
    output_contract: dict[str, Any] | None,
) -> dict[str, Any]:
    """Parse stdout and, when a contract exists, validate it.

    Returns a mapping with ``parsed``, ``result_structured``,
    ``validation_status``, ``validation_errors`` and ``preview``. A schema
    violation is reported here; the executor turns it into a task failure
    (never a retry).
    """
    raw = stdout or ""
    result: dict[str, Any] = {
        "parsed": None,
        "result_structured": None,
        "validation_status": "not_applicable",
        "validation_errors": None,
        "preview": preview(raw),
    }

    if not output_contract:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return result
        result["parsed"] = parsed
        result["result_structured"] = (
            parsed if isinstance(parsed, dict) else {"value": parsed}
        )
        return result

    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        result["validation_status"] = "invalid"
        result["validation_errors"] = [
            f"script stdout is not valid JSON: {exc}"
        ]
        return result

    result["parsed"] = parsed
    if not isinstance(parsed, dict):
        result["validation_status"] = "invalid"
        result["validation_errors"] = [
            "script stdout JSON must be an object to store as result_structured"
        ]
        return result

    schema = output_contract.get("json_schema") or {}
    try:
        validate(instance=parsed, schema=schema)
    except ValidationError as exc:
        path = ".".join(str(part) for part in exc.absolute_path) or "<root>"
        result["validation_status"] = "invalid"
        result["validation_errors"] = [f"{path}: {exc.message}"]
        return result

    result["result_structured"] = parsed
    result["validation_status"] = "valid"
    return result
