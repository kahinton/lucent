"""Tests for the Definitions pane in ``lucent-cli browse``.

The HTTP layer is mocked at the transport boundary, so the pane runs through
the real :class:`~lucent.cli.client.ApiClient` and the real definition
helpers it reuses. The import-containment test runs in a subprocess because a
module that is already imported in this process cannot be made to fail.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from lucent.cli.client import ApiClient
from lucent.cli.config import CliConfig
from lucent.cli.panes import Pane, build_panes
from lucent.cli.panes.definitions import (
    FILTER_ORDER,
    REFRESH_SECONDS,
    DefinitionsPane,
)

API_KEY = "sk-live-never-render-me"
PROPOSALS = "/api/definitions/proposals"
REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class Api:
    """A mutable fake server for the proposals queue."""

    def __init__(self) -> None:
        self.payload: dict[str, Any] = _payload()
        self.status = 200
        self.requests: list[httpx.Request] = []

    @property
    def count(self) -> int:
        return len(self.requests)

    def client(self) -> ApiClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.path != PROPOSALS:
                return httpx.Response(404, json={"detail": "no fake for path"})
            if self.status >= 400:
                return httpx.Response(
                    self.status, json={"detail": "proposals exploded"}
                )
            return httpx.Response(200, json=self.payload)

        return ApiClient(
            CliConfig(host="http://lucent.test", api_key=API_KEY),
            transport=httpx.MockTransport(handler),
            retries=0,
        )


def _proposal(
    definition_id: str,
    name: str,
    *,
    description: str = "A proposed definition.",
    reason: str = "A measurable problem this proposal fixes.",
    evidence: dict[str, Any] | None = None,
    status: str = "proposed",
    scope: str = "instance",
    **extra: Any,
) -> dict[str, Any]:
    row = {
        "id": definition_id,
        "name": name,
        "description": description,
        "status": status,
        "scope": scope,
        "created_by": "user-1",
        "created_at": "2026-12-16T10:00:00+00:00",
        "updated_at": "2026-12-16T10:30:00+00:00",
        "approved_by": None,
        "approved_at": None,
        "owner_approved_by": None,
        "owner_approved_at": None,
        "owner_user_id": None,
        "owner_group_id": None,
        "proposal_reason": reason,
        "proposal_evidence": evidence or {},
    }
    row.update(extra)
    return row


def _payload(
    *,
    agents: list[dict[str, Any]] | None = None,
    skills: list[dict[str, Any]] | None = None,
    hooks: list[dict[str, Any]] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    managed_tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    kinds = {
        "agents": agents or [],
        "skills": skills or [],
        "hooks": hooks or [],
        "mcp_servers": mcp_servers or [],
        "managed_tools": managed_tools or [],
    }
    return {**kinds, "total": sum(len(rows) for rows in kinds.values())}


def _pane(api: Api) -> DefinitionsPane:
    return DefinitionsPane(client=api.client())


def _text(pane: DefinitionsPane, width: int = 120) -> str:
    return "\n".join(pane.render(width))


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_pane_declares_the_protocol_and_is_manual_only() -> None:
    pane = DefinitionsPane(client=Api().client())
    assert isinstance(pane, Pane)
    assert pane.key == "definitions"
    assert pane.title == "Definitions"
    assert pane.refresh_seconds is None
    assert REFRESH_SECONDS is None
    assert pane.handle_key("r") is False, "r belongs to the container"
    assert pane.handle_key("escape") is False, "the container exits from the list"


def test_filter_order_is_all_then_every_kind() -> None:
    assert FILTER_ORDER == (
        "all",
        "agents",
        "skills",
        "hooks",
        "mcp-servers",
        "tools",
    )


# ---------------------------------------------------------------------------
# List level
# ---------------------------------------------------------------------------


def test_list_groups_by_kind_with_each_proposals_own_summary() -> None:
    api = Api()
    api.payload = _payload(
        agents=[_proposal("a-1", "tidy-agent", description="Keeps work tidy.")],
        skills=[_proposal("s-1", "mcp-tool-call-contract")],
        hooks=[_proposal("h-1", "audit-hook")],
        mcp_servers=[_proposal("m-1", "weather-server")],
        managed_tools=[_proposal("t-1", "docker-ops")],
    )
    pane = _pane(api)
    pane.load()
    text = _text(pane)

    positions = [
        text.index(heading)
        for heading in ("agents (1)", "skills (1)", "hooks (1)", "mcp-servers (1)", "tools (1)")
    ]
    assert positions == sorted(positions), "kinds render in the documented order"

    for name in (
        "tidy-agent",
        "mcp-tool-call-contract",
        "audit-hook",
        "weather-server",
        "docker-ops",
    ):
        assert name in text
    assert "Keeps work tidy." in text, "the description is a judgement aid in the list"
    assert "why: A measurable problem this proposal fixes." in text
    assert "5 pending proposals · kind: all" in text
    assert any(line.startswith("> ") for line in pane.render(120)), "cursor is visible"


def test_a_long_summary_is_previewed_not_silently_cut_mid_word() -> None:
    api = Api()
    api.payload = _payload(
        skills=[
            _proposal(
                "s-1",
                "long-summary",
                description="word " * 100,
                reason="reason " * 100,
            )
        ]
    )
    pane = _pane(api)
    pane.load()
    text = _text(pane)

    assert "…" in text, "an over-long summary is marked as a preview"
    assert "why: reason reason" in text


def test_single_key_filter_cycles_every_kind_and_back_to_all() -> None:
    api = Api()
    api.payload = _payload(
        agents=[_proposal("a-1", "an-agent")],
        skills=[_proposal("s-1", "a-skill")],
        hooks=[_proposal("h-1", "a-hook")],
        mcp_servers=[_proposal("m-1", "an-mcp-server")],
        managed_tools=[_proposal("t-1", "a-tool")],
    )
    pane = _pane(api)
    pane.load()

    seen = [FILTER_ORDER[0]]
    for _step in range(len(FILTER_ORDER) - 1):
        assert pane.handle_key("f") is True
        seen.append(FILTER_ORDER[pane._filter_index])
    assert seen == list(FILTER_ORDER)

    assert pane.handle_key("f") is True, "the cycle wraps back to all"
    assert "kind: all" in pane.status()

    # While a single kind is selected only that kind is drawn.
    for _step in range(FILTER_ORDER.index("mcp-servers")):
        pane.handle_key("f")
    text = _text(pane)
    assert "mcp-servers (1)" in text
    assert "an-mcp-server" in text
    assert "agents (1)" not in text
    assert "kind: mcp-servers" in pane.status()

    assert pane.handle_key("f") is True
    assert "kind: tools" in pane.status()
    assert pane.handle_key("f") is True
    assert "kind: all" in pane.status()


def test_empty_queue_and_empty_kind_are_named() -> None:
    api = Api()
    pane = _pane(api)
    pane.load()
    assert "No pending definition proposals." in _text(pane)

    pane.handle_key("f")  # agents
    assert "No pending agents proposals." in _text(pane)


def test_list_failure_is_inline_and_the_next_refresh_recovers() -> None:
    api = Api()
    api.status = 500
    pane = _pane(api)
    pane.load()
    text = _text(pane)
    assert "definition proposals unavailable" in text
    assert "proposals exploded" in text
    assert pane.status().startswith("error")

    api.status = 200
    api.payload = _payload(agents=[_proposal("a-1", "back-online")])
    pane.load()
    text = _text(pane)
    assert "back-online" in text
    assert "unavailable" not in text


# ---------------------------------------------------------------------------
# Detail level
# ---------------------------------------------------------------------------


def test_enter_opens_the_body_and_evidence_and_escape_returns() -> None:
    api = Api()
    api.payload = _payload(
        agents=[
            _proposal(
                "a-1",
                "tidy-agent",
                description="A long description that must survive wrapping. " * 10,
                reason="The review queue had no terminal surface.",
                evidence={"source": "review-sweep", "carrier": "missing-row-42"},
            )
        ]
    )
    pane = _pane(api)
    pane.load()

    assert pane.handle_key("enter") is True
    text = _text(pane)
    assert "tidy-agent" in text
    assert "kind" in text and "agents" in text
    assert "description" in text
    assert "must survive wrapping." in text
    assert "proposal reason" in text
    assert "The review queue had no terminal surface." in text
    assert "evidence" in text
    assert "source" in text and "review-sweep" in text
    assert "carrier" in text and "missing-row-42" in text
    assert pane.status() == "detail · agents · proposed"

    assert pane.handle_key("escape") is True
    assert "tidy-agent" in _text(pane)
    assert pane.status().startswith("1 proposal")


def test_detail_shows_the_kind_specific_fields_the_payload_carries() -> None:
    api = Api()
    api.payload = _payload(
        mcp_servers=[
            _proposal(
                "m-1",
                "weather-server",
                server_type="http",
                url="https://example.test/mcp",
            )
        ]
    )
    pane = _pane(api)
    pane.load()
    pane.handle_key("f")  # agents
    pane.handle_key("f")  # skills
    pane.handle_key("f")  # hooks
    pane.handle_key("f")  # mcp-servers
    pane.handle_key("enter")

    text = _text(pane)
    assert "definition" in text
    assert "server_type" in text and "http" in text
    assert "url" in text and "https://example.test/mcp" in text


def test_a_proposal_that_leaves_the_queue_is_labelled_on_refresh() -> None:
    api = Api()
    api.payload = _payload(agents=[_proposal("a-1", "vanishing-proposal")])
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")

    api.payload = _payload()
    pane.load()
    text = _text(pane)

    assert "no longer pending" in text
    assert "last-known copy" in text
    assert "vanishing-proposal" in text, "the last-known body is not swapped out"
    assert pane.status() == "detail · unavailable"
    assert pane.handle_key("escape") is True
    assert "No pending definition proposals." in _text(pane)


def test_detail_failure_is_contained_when_the_queue_is_unreachable() -> None:
    api = Api()
    api.payload = _payload(agents=[_proposal("a-1", "an-agent")])
    pane = _pane(api)
    pane.load()
    pane.handle_key("enter")

    api.status = 503
    pane.load()
    text = _text(pane)
    assert "Server error (HTTP 503): proposals exploded." in text
    assert "last-known copy" in text
    assert "an-agent" in text
    assert pane.status() == "detail · unavailable"
    assert pane.handle_key("escape") is True
    assert "press r to retry" in _text(pane)


def test_the_api_key_is_never_rendered() -> None:
    api = Api()
    api.payload = _payload(agents=[_proposal("a-1", "an-agent")])
    pane = _pane(api)
    pane.load()
    list_text = _text(pane)
    pane.handle_key("enter")
    detail_text = _text(pane)

    assert API_KEY not in list_text
    assert API_KEY not in detail_text


# ---------------------------------------------------------------------------
# Registry and import containment
# ---------------------------------------------------------------------------


def test_the_registry_closes_the_tab_set_with_handoffs_then_definitions() -> None:
    panes = build_panes()
    titles = [pane.title for pane in panes]
    assert titles[-2:] == ["Handoffs", "Definitions"]
    assert titles.index("Handoffs") > titles.index("Requests")
    assert "Memories" in titles and "Activity" in titles


#: The module names the pane registry imports lazily. Blocking one must leave
#: the command tree and every other pane intact.
PANE_MODULES = {
    "lucent.cli.panes.handoffs": "HandoffsPane",
    "lucent.cli.panes.definitions": "DefinitionsPane",
}

CONTAINMENT_SCRIPT = """
import contextlib
import importlib.abc
import io
import sys

BLOCKED = set({blocked!r})


class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in BLOCKED:
            raise ImportError("blocked for containment test: " + fullname)
        return None


sys.meta_path.insert(0, Blocker())

import lucent.cli.main as main  # noqa: E402

print("EAGER:" + ",".join(sorted(name for name in BLOCKED if name in sys.modules)))

buffer = io.StringIO()
with contextlib.redirect_stdout(buffer):
    try:
        code = main.run(["--help"])
    except SystemExit as exc:
        code = exc.code
help_text = buffer.getvalue()
print("EXIT:" + str(code))
print("HELP_BROWSE:" + str("browse" in help_text))
print("HELP_GROUPS:" + str("handoff" in help_text and "definition" in help_text))
print("HELP_OK:" + str("Terminal client for a Lucent instance." in help_text))

from lucent.cli.panes import UnavailablePane, build_panes  # noqa: E402

panes = build_panes()
print("TITLES:" + "|".join(pane.title for pane in panes))
print(
    "UNAVAILABLE:"
    + "|".join(pane.title for pane in panes if isinstance(pane, UnavailablePane))
)
"""


def _field(output: str, name: str) -> str:
    for line in output.splitlines():
        if line.startswith(name + ":"):
            return line[len(name) + 1 :]
    raise AssertionError(f"no {name} line in output:\n{output}")


@pytest.mark.parametrize(
    "blocked",
    [
        ("lucent.cli.panes.handoffs",),
        ("lucent.cli.panes.definitions",),
        ("lucent.cli.panes.handoffs", "lucent.cli.panes.definitions"),
    ],
    ids=["handoffs", "definitions", "both"],
)
def test_a_broken_pane_import_cannot_break_help_or_the_other_panes(
    blocked: tuple[str, ...],
) -> None:
    script = CONTAINMENT_SCRIPT.format(blocked=tuple(blocked))
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout

    assert _field(output, "EAGER") == "", "the command tree must not import panes eagerly"
    assert _field(output, "EXIT") == "0", "lucent-cli --help must still exit cleanly"
    assert _field(output, "HELP_BROWSE") == "True"
    assert _field(output, "HELP_GROUPS") == "True"
    assert _field(output, "HELP_OK") == "True"

    titles = [title for title in _field(output, "TITLES").split("|") if title]
    unavailable = [
        title for title in _field(output, "UNAVAILABLE").split("|") if title
    ]
    for pane_title in ("Activity", "Memories", "Requests"):
        assert pane_title in titles, f"{pane_title} disappeared when {blocked} broke"

    for module in PANE_MODULES:
        attribute = PANE_MODULES[module]
        if module in blocked:
            assert attribute in unavailable, f"{attribute} was not contained"
        else:
            assert attribute not in unavailable, f"{attribute} failed unexpectedly"
