"""``lucent-cli health`` — the first-run reachability diagnostic.

This is the one command that must work before the user can log in, so it talks
to ``GET /api/health`` directly instead of going through
:class:`~lucent.cli.client.ApiClient`: the shared client attaches the bearer
credential when one is configured, and a health probe must never send an
``Authorization`` header (it is diagnostic, not authenticated).

The probe separates three outcomes that call for three different fixes:

``healthy``
    Reachable and 2xx: the server is running and reports itself well.
``unhealthy``
    Reachable but non-2xx: the server process is up but ``/api/health`` says
    something is wrong. Check the server logs.
``unreachable``
    No HTTP response at all. The reason is named — connection refused, DNS
    resolution failure, or timeout — because "unreachable" alone does not tell
    the user what to change.

A hung probe is worse than a failed one, so the connect timeout is short by
design. Output carries the HTTP status, the response body, and the latency in
milliseconds. ``--json`` uses the standard envelope; like ``auth status`` a
non-healthy probe still emits ``ok: true`` data and signals the problem with a
non-zero exit code.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from lucent import __version__
from lucent.cli import emit_json, json_envelope
from lucent.cli.config import CliConfig

COMMAND_NAME = "health"
HEALTH_PATH = "/api/health"

#: Short on purpose: the probe exists to fail fast and explain itself.
DEFAULT_TIMEOUT_SECONDS = 5.0

_BODY_SUMMARY_LIMIT = 240

#: Fragments httpx/OS errors use for a name-resolution failure. Checked before
#: the refusal heuristics, since a resolver failure is not a refused socket.
_DNS_MARKERS = (
    "name or service not known",
    "nodename nor servname",
    "name resolution",
    "getaddrinfo",
    "no address associated",
    "temporary failure in name resolution",
    "errno -2",
    "errno -3",
    "errno -5",
)


@dataclass(frozen=True)
class HealthResult:
    """One probe's observation. ``kind`` is the three-way classification."""

    host: str
    kind: str  # "healthy" | "unhealthy" | "unreachable"
    latency_ms: float
    status_code: int | None = None
    body: Any = None
    #: ``timeout`` / ``dns`` / ``refused`` / ``connection`` for unreachable.
    reason: str | None = None
    error: str | None = None

    @property
    def reachable(self) -> bool:
        return self.kind != "unreachable"

    @property
    def healthy(self) -> bool:
        return self.kind == "healthy"


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


def _probe(
    config: CliConfig,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> HealthResult:
    """Probe ``GET /api/health`` and classify the outcome."""
    url = config.host.rstrip("/") + HEALTH_PATH
    budget = httpx.Timeout(timeout, connect=min(timeout, DEFAULT_TIMEOUT_SECONDS))
    headers = {
        "Accept": "application/json",
        "User-Agent": f"lucent-cli/{__version__}",
    }
    started = time.monotonic()
    try:
        with httpx.Client(
            timeout=budget, transport=transport, follow_redirects=False
        ) as client:
            response = client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        return _unreachable(config.host, started, "timeout", exc)
    except httpx.ConnectError as exc:
        reason = "dns" if _looks_like_dns(str(exc)) else "refused"
        return _unreachable(config.host, started, reason, exc)
    except httpx.HTTPError as exc:
        return _unreachable(config.host, started, "connection", exc)

    latency = (time.monotonic() - started) * 1000.0
    body = _decode_body(response)
    if 200 <= response.status_code < 300:
        kind = "healthy"
    else:
        kind = "unhealthy"
    return HealthResult(
        host=config.host,
        kind=kind,
        latency_ms=latency,
        status_code=response.status_code,
        body=body,
    )


def _unreachable(
    host: str, started: float, reason: str, exc: Exception
) -> HealthResult:
    latency = (time.monotonic() - started) * 1000.0
    detail = " ".join(str(exc).split()) or exc.__class__.__name__
    return HealthResult(
        host=host,
        kind="unreachable",
        latency_ms=latency,
        reason=reason,
        error=detail,
    )


def _looks_like_dns(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _DNS_MARKERS)


def _decode_body(response: httpx.Response) -> Any:
    """The decoded JSON body, or the text body when it is not JSON."""
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _body_summary(body: Any) -> str:
    if body is None:
        return "(empty response body)"
    if isinstance(body, str):
        text = body
    else:
        text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    collapsed = " ".join(text.split())
    if len(collapsed) <= _BODY_SUMMARY_LIMIT:
        return collapsed
    return collapsed[: _BODY_SUMMARY_LIMIT - 1] + "…"


def _is_loopback(host: str) -> bool:
    hostname = (urlsplit(host).hostname or "").lower()
    return hostname in {"127.0.0.1", "localhost", "::1"}


def _human_report(result: HealthResult, *, timeout: float) -> str:
    host = result.host
    latency = f"{result.latency_ms:.1f} ms"

    if result.kind == "healthy":
        return (
            f"Lucent at {host} is healthy "
            f"(HTTP {result.status_code}, {latency}).\n"
            f"Response: {_body_summary(result.body)}"
        )

    if result.kind == "unhealthy":
        return (
            f"Lucent at {host} is reachable but unhealthy "
            f"(HTTP {result.status_code}, {latency}).\n"
            f"Response: {_body_summary(result.body)}\n"
            "The server is running, but /api/health reports a problem. "
            "Check the server logs."
        )

    if result.reason == "timeout":
        detail = f"the connection timed out after {timeout:g}s"
    elif result.reason == "dns":
        detail = "the host name could not be resolved (DNS)"
    elif result.reason == "refused":
        detail = "the connection was refused — nothing is listening on that address"
    else:
        detail = result.error or "the connection failed"

    lines = [f"Lucent at {host} is unreachable: {detail}."]
    if result.reason in {"refused", "timeout"} and _is_loopback(host):
        lines.append(
            "No server appears to be running locally. Start Lucent, or point the "
            "CLI at another host with `lucent-cli config show`."
        )
    else:
        lines.append(
            "Check the host and network, then confirm the configured host with "
            "`lucent-cli config show`."
        )
    return "\n".join(lines)


def _json_data(result: HealthResult) -> dict[str, Any]:
    return {
        "host": result.host,
        "reachable": result.reachable,
        "healthy": result.healthy,
        "status": result.status_code,
        "body": result.body,
        "latency_ms": round(result.latency_ms, 1),
        "reason": result.reason,
        "error": result.error,
    }


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Attach the ``health`` command to *subparsers*."""
    parser = subparsers.add_parser(
        COMMAND_NAME,
        help="Check server health",
        description=(
            "Probe GET /api/health on the configured host and report "
            "reachability, HTTP status, response body, and latency. Needs no "
            "API key."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=(
            "Connection timeout for the probe "
            f"(default: {DEFAULT_TIMEOUT_SECONDS:g})."
        ),
    )
    return parser


def run(
    args: argparse.Namespace,
    config: CliConfig,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Probe the server and report. Registered as ``COMMANDS['health']``.

    ``transport`` is an injection seam for tests; the entrypoint never passes
    it. Nothing here reads ``config.api_key``, so no credential can leak into
    the request.
    """
    timeout = float(getattr(args, "timeout", None) or DEFAULT_TIMEOUT_SECONDS)
    result = _probe(config, transport=transport, timeout=timeout)

    if config.json_output:
        emit_json(
            json_envelope(
                command=COMMAND_NAME,
                ok=True,
                data=_json_data(result),
            )
        )
    else:
        print(_human_report(result, timeout=timeout), file=sys.stdout)

    return 0 if result.healthy else 1


COMMANDS = {COMMAND_NAME: run}

__all__ = [
    "COMMANDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "HEALTH_PATH",
    "HealthResult",
    "add_parser",
    "run",
]
